"""Fault campaign on a real cluster: one process, or one container, per member.

    python tests/raft_campaign.py --seconds 60
    python tests/raft_campaign.py --seconds 300 --containers --packages DIRECTORY

While clients reserve, commit, release and read through every member, members
are killed, frozen, restarted and given new keys, and somebody who is not one
of them keeps connecting to them. In containers, each with its own address, the
network between the members also fails: isolated members, dead links, links that
work in one direction only, lost packets. Containers on one machine are not
distinct hosts: they share its kernel, its clock and its disk.

An operation that got no answer may have happened or not. Whatever the faults:

* a state that is read contains nothing that was not asked for, and all that was
  acknowledged before the read, or before anything else that it contains;
* the states that are read follow one another, in the order of real time;
* a reservation is refused only if there may have been no room for it;
* one key never has two reservations, and reserved + committed <= capacity;
* once the faults are over, all the members hold the same state;
* who is not a member gets nothing past the TLS handshake.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import itertools
import json
import os
import platform
import random
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from raft_pki import ClusterPKI
from tenir_governance.operations.raft_codec import PROTOCOL_V1

ROOT = Path(__file__).resolve().parents[1]
CLUSTER = "campaign"
CAPACITY = 300  # of each budget; when one is used up, clients open the next one


class Violation(AssertionError):
    """The cluster broke a promise."""


class Unanswered(Exception):
    """No answer: whether the operation has happened is not known."""


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------

class Member:
    """Its process can be stopped at any time; this object remains."""

    def __init__(self, address: str, log):
        self.address = address
        self.process: subprocess.Popen | None = None
        self.runs = 0
        self.software: dict[str, str] = {}
        self._log = log
        self._numbers = itertools.count(1)
        self._answers: dict[int, Future] = {}
        self._ended: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def start(self, command: list[str]) -> None:
        self._answers = {0: Future()}
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, text=True,
            env={**os.environ, "TENIR_ENV": "test", "PYTHONPATH": str(ROOT)},
        )
        started = self._answers[0]
        threading.Thread(target=self._read, args=(self.process, self._answers), daemon=True).start()
        self.software = started.result(60)

    def _read(self, process, answers) -> None:
        for line in process.stdout:
            answer = json.loads(line)
            if "error" in answer:
                answers.pop(answer["id"]).set_exception(Unanswered(answer["error"]))
            else:
                answers.pop(answer["id"]).set_result(answer["value"])
        with self._lock:
            self._ended = process
        for waiting in answers.values():
            waiting.set_exception(Unanswered("the member has stopped"))

    def call(self, name: str, *args, timeout: float = 90.0):
        future: Future = Future()
        with self._lock:
            if self._ended is self.process:
                raise Unanswered("the member is not running")
            number = next(self._numbers)
            self._answers[number] = future
            try:
                self.process.stdin.write(json.dumps({"id": number, "call": name, "args": args}) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise Unanswered("the member is not running") from exc
        try:
            return future.result(timeout)
        except TimeoutError as exc:
            raise Violation(f"{self.address} did not answer {name} within {timeout} seconds") from exc

    def stop(self) -> None:
        """End its input, which makes it stop by itself."""
        with contextlib.suppress(OSError, ValueError):
            self.process.stdin.close()
        self.process.wait(60)


class Processes:
    """Every member is a process of this machine, on the loopback interface."""

    kinds = ("kill", "kill leader", "kill all", "freeze", "freeze leader", "restart one by one", "new key")
    description = "processes on one host, loopback interface"
    dropped = 0  # packets

    def __init__(self, directory: str, count: int):
        self.directory = Path(directory)
        self.pki = ClusterPKI(self.directory / "pki", CLUSTER)
        self.log = open(self.directory / "members.log", "ab")
        self.members = [Member(address, self.log) for address in self.addresses(count)]
        for member in self.members:
            self.pki.credentials(member.address)
            self.start(member)

    def addresses(self, count: int) -> list[str]:
        sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
        try:
            return [f"127.0.0.1:{item.getsockname()[1]}" for item in sockets]
        finally:
            for item in sockets:
                item.close()

    def arguments(self, member: Member, directory: Path) -> list[str]:
        return [
            "--address", member.address, "--cluster", CLUSTER,
            "--store", str(directory / "stores" / member.address.replace(":", "_")),
            "--credentials", str(directory / "pki" / member.address.replace(":", "_")),
            "--peers", *(other.address for other in self.members if other is not member),
        ]

    def command(self, member: Member) -> list[str]:
        return [sys.executable, str(ROOT / "tests/raft_member.py"), *self.arguments(member, self.directory)]

    def start(self, member: Member) -> None:
        member.runs += 1
        member.start(self.command(member))

    def kill(self, member: Member) -> None:
        member.process.kill()
        member.process.wait()

    @contextlib.contextmanager
    def frozen(self, member: Member):
        member.process.send_signal(signal.SIGSTOP)
        try:
            yield
        finally:
            member.process.send_signal(signal.SIGCONT)

    def close(self) -> None:
        for member in self.members:
            if member.process is not None and member.process.poll() is None:
                self.kill(member)
        self.log.close()


class Containers(Processes):
    """Every member is in a container, with its own address on a private network."""

    kinds = Processes.kinds + (
        "isolate", "isolate leader", "dead link", "one direction", "lost packets",
    )
    description = "containers on one host, one address each on a private bridge network"

    def __init__(self, directory: str, count: int, *, image: str, packages: str, subnet: str):
        self.image, self.packages, self.subnet = image, os.path.abspath(packages), subnet
        self.name = f"tenir-raft-{os.getpid()}"
        self.dropped = 0
        self._docker("network", "create", "--subnet", f"{subnet}.0/24", self.name)
        try:
            super().__init__(directory, count)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _docker(*arguments: str) -> str:
        return subprocess.run(
            ["docker", *arguments], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def addresses(self, count: int) -> list[str]:
        return [f"{self.subnet}.{number}:7000" for number in range(11, 11 + count)]

    def _container(self, member: Member) -> str:
        return f"{self.name}-{member.address.split(':')[0]}-{member.runs}"

    def command(self, member: Member) -> list[str]:
        return [
            "docker", "run", "--rm", "--interactive", "--init", "--name", self._container(member),
            "--network", self.name, "--ip", member.address.split(":")[0],
            "--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--cap-drop", "ALL",
            "--env", "TENIR_ENV=test", "--env", "PYTHONPATH=/source:/packages",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--volume", f"{ROOT}:/source:ro", "--volume", f"{self.packages}:/packages:ro",
            "--volume", f"{self.directory.resolve()}:/campaign",
            self.image, "python", "/source/tests/raft_member.py", "--between-hosts",
            *self.arguments(member, Path("/campaign")),
        ]

    def kill(self, member: Member) -> None:
        self._docker("kill", self._container(member))
        member.process.wait()

    @contextlib.contextmanager
    def frozen(self, member: Member):
        self._docker("pause", self._container(member))
        try:
            yield
        finally:
            self._docker("unpause", self._container(member))

    def _filter(self, member: Member, *rule: str) -> str:
        """Change or list the packet filter of one container, from outside of it."""
        process = self._docker("inspect", "--format", "{{.State.Pid}}", self._container(member))
        return subprocess.run(
            ["nsenter", f"--net=/proc/{process}/ns/net", "iptables", "--wait", *rule],
            check=True, capture_output=True, text=True,
        ).stdout

    @contextlib.contextmanager
    def dropping(self, routes, probability: float = 1.0):
        """Drop what goes from one member to another, for some (from, to)."""
        some = [] if probability == 1.0 else [
            "--match", "statistic", "--mode", "random", "--probability", str(probability),
        ]
        receivers = {receiver.address: receiver for _, receiver in routes}
        try:
            for sender, receiver in routes:
                self._filter(
                    receiver, "--append", "INPUT", "--source", sender.address.split(":")[0],
                    *some, "--jump", "DROP",
                )
            yield
        finally:
            for receiver in receivers.values():
                rules = self._filter(receiver, "--list", "INPUT", "--verbose", "--exact", "--numeric")
                self.dropped += sum(int(rule.split()[0]) for rule in rules.splitlines() if " DROP " in rule)
                self._filter(receiver, "--flush", "INPUT")

    def close(self) -> None:
        for member in getattr(self, "members", ()):
            if member.process is not None and member.process.poll() is None:
                self.kill(member)
        if hasattr(self, "log"):
            self.log.close()
        self._docker("network", "rm", self.name)


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

_PROGRESS = {"RESERVED": 1, "COMMITTED": 2, "RELEASED": 2}


class Reservation(NamedTuple):
    reservation_id: str
    amount: int
    state: str


class Read(NamedTuple):
    budget: str
    started: float
    ended: float
    reservations: dict[str, Reservation]  # by key

    def progress(self) -> int:
        return sum(_PROGRESS[item.state] for item in self.reservations.values())


class Acknowledged(NamedTuple):
    when: float
    budget: str
    key: str
    reservation_id: str
    state: str


class Refused(NamedTuple):
    budget: str
    started: float
    ended: float
    amount: int


class History:
    """What clients asked, what they were told, and whether it can be true."""

    def __init__(self):
        self.lock = threading.Lock()
        self.amounts: dict[str, int] = {}
        self.asked: dict[tuple[str, str], tuple[str, float]] = {}  # (key, state) -> budget, first time
        self.acknowledged: list[Acknowledged] = []
        self.refused: list[Refused] = []
        self.reads: list[Read] = []
        self.counts = collections.Counter()
        self.latencies = collections.defaultdict(list)

    def ask(self, budget: str, key: str, state: str, amount: int | None = None) -> None:
        with self.lock:
            self.asked.setdefault((key, state), (budget, time.monotonic()))
            if amount is not None:
                self.amounts[key] = amount

    def check(self) -> None:
        for budget in sorted({read.budget for read in self.reads}):
            reads = [read for read in self.reads if read.budget == budget]
            acknowledged = [item for item in self.acknowledged if item.budget == budget]
            for read in reads:
                self._check_contents(read, acknowledged)
            self._check_order(reads)
        for refusal in self.refused:
            self._check_refusal(refusal)

    def _check_contents(self, read: Read, acknowledged: list[Acknowledged]) -> None:
        latest = read.started
        for key, seen in read.reservations.items():
            budget, asked_at = self.asked.get((key, seen.state), (None, 0.0))
            if budget != read.budget or asked_at > read.ended or seen.amount != self.amounts[key]:
                raise Violation(f"{key} is read as {seen}, which nobody had asked for")
            latest = max(latest, asked_at)
        # The state is later than the start of the read, and than the start of
        # every operation it contains: so it has all that had ended by then.
        for told in acknowledged:
            seen = read.reservations.get(told.key)
            if seen is not None and seen.reservation_id != told.reservation_id:
                raise Violation(f"{told.key} has two reservations")
            if told.when < latest and (seen is None or _PROGRESS[seen.state] < _PROGRESS[told.state]):
                raise Violation(f"{told.key} was {told.state} and is later read as {seen}")
            if seen is not None and _PROGRESS[seen.state] == _PROGRESS[told.state] and seen.state != told.state:
                raise Violation(f"{told.key} was {told.state} and is read as {seen}")

    @staticmethod
    def _check_order(reads: list[Read]) -> None:
        # Reservations only progress. If the reads can be ordered at all, this
        # is the order, and each one contains the previous one.
        ordered = sorted(reads, key=Read.progress)
        for earlier, later in itertools.pairwise(ordered):
            for key, seen in earlier.reservations.items():
                then = later.reservations.get(key)
                if then != seen and (then is None or _PROGRESS[then.state] <= _PROGRESS[seen.state]):
                    raise Violation(f"two reads disagree on what happened to {key}")
        for read in reads:
            if any(other.ended < read.started and other.progress() > read.progress() for other in reads):
                raise Violation("a read returned an older state than one that had ended before it")

    def _check_refusal(self, refusal: Refused) -> None:
        possible = sum(
            self.amounts[key] for (key, state), (budget, asked_at) in self.asked.items()
            if state == "RESERVED" and budget == refusal.budget and asked_at < refusal.ended
        ) - sum(
            self.amounts[item.key] for item in self.acknowledged
            if item.state == "RELEASED" and item.budget == refusal.budget and item.when < refusal.started
        )
        # The refused request is itself among those that were asked for.
        if possible <= CAPACITY:
            raise Violation(f"{refusal.amount} was refused although {possible} at most could be in use")


# ---------------------------------------------------------------------------
# Campaign
# ---------------------------------------------------------------------------

class Campaign:
    def __init__(self, cluster: Processes, seed: int, clients: int = 6):
        self.cluster = cluster
        self.history = History()
        self.faults: list[tuple[float, str]] = []
        self.strangers = collections.Counter()
        self._rng = random.Random(seed)
        self._clients = [random.Random(f"{seed}/{number}") for number in range(clients)]
        self._budgets: list[str] = []
        self._opening = threading.Lock()
        self._stop = threading.Event()
        self._started = time.monotonic()

    def run(self, seconds: float) -> None:
        if not all(member.call("wait_ready", 30.0) for member in self.cluster.members):
            raise Violation("the cluster does not start")
        self._open_budget(random.Random(0), after=None)
        self._started = time.monotonic()
        with ThreadPoolExecutor(len(self._clients) + 1) as pool:
            work = [pool.submit(self._client, number, rng) for number, rng in enumerate(self._clients)]
            work.append(pool.submit(self._stranger, random.Random(self._rng.random())))
            try:
                self._make_faults(seconds)
            finally:
                self._stop.set()
            for client in work:
                client.result()
        self._finish()

    # -- clients -------------------------------------------------------------

    def _client(self, number: int, rng: random.Random) -> None:
        mine: list[Acknowledged] = []
        try:
            for step in itertools.count():
                if self._stop.is_set():
                    return
                choice = rng.random()
                if choice < 0.5 or not mine:
                    self._reserve(rng, f"client-{number}-{step}", mine)
                elif choice < 0.75:
                    self._settle(rng, mine.pop(rng.randrange(len(mine))))
                else:
                    self._read(rng.choice(self.cluster.members), rng.choice(self._budgets[-2:]))
                time.sleep(rng.uniform(0.0, 0.1))
        finally:
            self._stop.set()  # an error here ends the campaign

    def _ask(self, member: Member, name: str, *args):
        started = time.monotonic()
        try:
            value = member.call(name, *args)
        except Unanswered:
            self.history.counts[f"{name}: unanswered"] += 1
            raise
        self.history.latencies[name].append(time.monotonic() - started)
        return value

    def _open_budget(self, rng: random.Random, after: str | None) -> None:
        with self._opening:
            if self._budgets and self._budgets[-1] != after:
                return  # another client did
            name = f"budget-{len(self._budgets) + 1}"
            while not self._stop.is_set():
                try:
                    status = self._ask(rng.choice(self.cluster.members), "register_resource", name, str(CAPACITY))
                except Unanswered:
                    time.sleep(0.1)
                    continue
                if status not in ("REGISTERED", "ALREADY_REGISTERED"):
                    raise Violation(f"{name} cannot be registered: {status}")
                self._budgets.append(name)
                return

    def _reserve(self, rng: random.Random, key: str, mine: list[Acknowledged]) -> None:
        amount, budget = rng.randint(1, 9), self._budgets[-1]
        self.history.ask(budget, key, "RESERVED", amount)
        started = time.monotonic()
        # Until it is answered, with the same key: that is what keys are for.
        while not self._stop.is_set():
            try:
                result = self._ask(rng.choice(self.cluster.members), "reserve", key, str(amount), budget)
            except Unanswered:
                time.sleep(0.1)
                continue
            status = result["status"]
            self.history.counts[f"reserve: {status}"] += 1
            if status == "RESERVED":
                mine.append(self._acknowledge(budget, key, result["reservation_id"], status))
            elif status == "INSUFFICIENT_BUDGET":
                self.history.refused.append(Refused(budget, started, time.monotonic(), amount))
                self._open_budget(rng, after=budget)
            elif status != "ERROR":
                raise Violation(f"a new reservation answered {status}")
            if status != "ERROR":
                return

    def _settle(self, rng: random.Random, reservation: Acknowledged) -> None:
        name, state = rng.choice((("commit", "COMMITTED"), ("release", "RELEASED")))
        budget, key, reservation_id = reservation[1:4]
        self.history.ask(budget, key, state)
        try:
            status = self._ask(rng.choice(self.cluster.members), name, reservation_id)["status"]
        except Unanswered:
            return
        self.history.counts[f"{name}: {status}"] += 1
        # The backend tries several times, and may find that its first attempt
        # was applied: a commit is then ALREADY_COMMITTED, a release INVALID_STATE.
        if status in (state, "ALREADY_COMMITTED", "INVALID_STATE"):
            self._acknowledge(budget, key, reservation_id, state)
        elif status != "ERROR":
            raise Violation(f"{name} of an acknowledged reservation answered {status}")

    def _acknowledge(self, *what: str) -> Acknowledged:
        acknowledged = Acknowledged(time.monotonic(), *what)
        self.history.acknowledged.append(acknowledged)
        return acknowledged

    def _read(self, member: Member, budget: str) -> dict | None:
        started = time.monotonic()
        try:
            state = self._ask(member, "get_state", budget)
        except Unanswered:
            return None
        ended, used = time.monotonic(), collections.Counter()
        reservations = {}
        for record in state["reservations"]:
            if record["key"] in reservations:
                raise Violation(f"{record['key']} has two reservations")
            seen = Reservation(record["reservation_id"], int(record["amount"]), record["state"])
            reservations[record["key"]] = seen
            used[seen.state] += seen.amount
        if (int(state["reserved"]), int(state["committed"])) != (used["RESERVED"], used["COMMITTED"]):
            raise Violation(f"the totals of {budget} do not match its reservations")
        if used["RESERVED"] + used["COMMITTED"] > CAPACITY:
            raise Violation(f"reserved + committed exceeds the capacity of {budget} (I8)")
        self.history.reads.append(Read(budget, started, ended, reservations))
        self.history.counts["get_state: answered"] += 1
        return state

    # -- a stranger ----------------------------------------------------------

    def _stranger(self, rng: random.Random) -> None:
        """Connect all along, in every way that must lead to nothing."""
        address = self.cluster.members[0].address
        contexts = {
            "no certificate": None,
            "another authority": ClusterPKI(self.cluster.directory / "forged", CLUSTER),
            "another cluster": ClusterPKI(
                self.cluster.directory / "neighbour", "neighbour", self.cluster.pki.authority,
            ),
        }
        for name, pki in contexts.items():
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            context.set_alpn_protocols([PROTOCOL_V1])
            if pki is not None:
                own = pki.credentials(address)
                context.load_cert_chain(own.certificate_file, own.private_key_file)
            contexts[name] = context
        silent: collections.deque[socket.socket] = collections.deque(maxlen=100)
        while not self._stop.wait(0.02):
            kind = rng.choice(("says nothing", "says nonsense", *contexts))
            host, _, port = rng.choice(self.cluster.members).address.partition(":")
            received = b""
            try:
                connection = socket.create_connection((host, int(port)), timeout=1.0)
                if kind == "says nothing":
                    silent.append(connection)
                elif kind == "says nonsense":
                    with connection:
                        connection.sendall(rng.randbytes(300))
                        received = connection.recv(100)
                        if received[:1] == b"\x15" and len(received) == 7:
                            received = b""  # TLS itself says that it is nonsense
                else:
                    with contexts[kind].wrap_socket(connection) as secured:
                        received = secured.recv(100)
            except OSError:
                pass  # refused; ssl.SSLError is an OSError
            if received:
                self._stop.set()
                raise Violation(f"a stranger ({kind}) received {received!r}")
            self.strangers[kind] += 1
        for connection in silent:
            connection.close()

    # -- faults --------------------------------------------------------------

    def _make_faults(self, seconds: float) -> None:
        """Every kind in turn, in a random order, until the time is over."""
        kinds: list[str] = []
        while time.monotonic() - self._started < seconds and not self._stop.is_set():
            time.sleep(self._rng.uniform(1.0, 3.0))
            if not kinds:
                kinds = self._rng.sample(self.cluster.kinds, len(self.cluster.kinds))
            kind = kinds.pop()
            started = time.monotonic() - self._started
            self._fault(kind)
            self.faults.append((round(started, 1), kind))

    def _fault(self, kind: str) -> None:
        cluster, rng = self.cluster, self._rng
        others = list(cluster.members)
        victim = self._leader() if kind.endswith("leader") else rng.choice(others)
        others.remove(victim)
        if kind.startswith("kill"):
            victims = cluster.members if kind == "kill all" else [victim]
            for member in victims:
                cluster.kill(member)
            time.sleep(rng.uniform(0.0, 4.0))
            for member in victims:
                cluster.start(member)
        elif kind.startswith("freeze"):
            with cluster.frozen(victim):
                time.sleep(rng.uniform(0.5, 8.0))
        elif kind == "restart one by one":
            for member in cluster.members:
                member.stop()
                cluster.start(member)
                if not member.call("wait_ready", 30.0):
                    raise Violation(f"{member.address} is not ready after a restart")
        elif kind == "new key":
            cluster.pki.credentials(victim.address)
            victim.call("reload_credentials")
        else:
            if kind.startswith("isolate"):
                routes = [route for other in others for route in ((victim, other), (other, victim))]
            elif kind == "dead link":
                routes = [(victim, others[0]), (others[0], victim)]
            elif kind == "one direction":
                routes = [(victim, other) for other in others]
            else:
                routes = list(itertools.permutations(cluster.members, 2))
            with cluster.dropping(routes, 0.2 if kind == "lost packets" else 1.0):
                time.sleep(rng.uniform(3.0, 12.0))

    def _leader(self) -> Member:
        for member in self.cluster.members:
            with contextlib.suppress(Unanswered):
                if member.call("is_leader"):
                    return member
        return self._rng.choice(self.cluster.members)

    # -- the end -------------------------------------------------------------

    def _finish(self) -> None:
        """Without faults every member answers again, and all say the same."""
        for member in self.cluster.members:
            if not member.call("wait_ready", 30.0):
                raise Violation(f"{member.address} does not recover")
        with ThreadPoolExecutor(16) as pool:
            for budget in self._budgets:
                states = list(pool.map(lambda member: self._read(member, budget), self.cluster.members))
                if None in states or any(state != states[0] for state in states):
                    raise Violation(f"members do not agree on {budget} at the end")
        for member in self.cluster.members:
            status = member.call("get_status")
            if status["fault"] or status["snapshot_error"]:
                raise Violation(f"{member.address} reports {status['fault'] or status['snapshot_error']}")
        self.history.check()

    def report(self) -> dict:
        writes = sorted(item.when for item in self.history.acknowledged)
        return {
            "members": len(self.cluster.members),
            "environment": self.cluster.description,
            "software of the members": self.cluster.members[0].software,
            "faults": self.faults,
            "packets dropped": self.cluster.dropped,
            "connections of strangers": dict(sorted(self.strangers.items())),
            "operations": dict(sorted(self.history.counts.items())),
            "budgets": len(self._budgets),
            "seconds per answered call": {
                name: {"median": round(sorted(times)[len(times) // 2], 3), "longest": round(max(times), 1)}
                for name, times in sorted(self.history.latencies.items())
            },
            "longest time without an acknowledged write": round(max(
                (later - earlier for earlier, later in itertools.pairwise(writes)), default=0.0,
            ), 1),
        }


def _subject() -> dict:
    """What was tested, and with what: a result is worth nothing without it."""
    def git(*arguments):
        return subprocess.run(
            ["git", "-C", str(ROOT), *arguments], check=True, capture_output=True, text=True,
        ).stdout.strip()

    return {
        "commit": git("rev-parse", "HEAD"), "tree": git("rev-parse", "HEAD^{tree}"),
        "modified files": git("status", "--porcelain").splitlines(), "kernel": platform.release(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Make the members of a real cluster fail")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--members", type=int, default=3)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--containers", action="store_true", help="needs docker, nsenter, iptables and root")
    parser.add_argument("--image", default="python:3.12-slim")
    parser.add_argument("--packages", help="directory with pysyncobj and cryptography for the image")
    parser.add_argument("--subnet", default="172.31.77", help="first three numbers of a free /24 network")
    parser.add_argument("--report", help="file for the JSON report")
    arguments = parser.parse_args()
    report = {"subject": _subject(), "started": datetime.now(timezone.utc).isoformat(), "seed": arguments.seed}
    with tempfile.TemporaryDirectory(prefix="raft_campaign_") as directory:
        if arguments.containers:
            cluster = Containers(
                directory, arguments.members, image=arguments.image,
                packages=arguments.packages, subnet=arguments.subnet,
            )
        else:
            cluster = Processes(directory, arguments.members)
        campaign = Campaign(cluster, arguments.seed)
        try:
            campaign.run(arguments.seconds)
            report["violation"] = None
        except Violation as exc:
            report["violation"] = str(exc)
        finally:
            cluster.close()
        report.update(campaign.report(), ended=datetime.now(timezone.utc).isoformat())
    text = json.dumps(report, indent=1)
    print(text)
    if arguments.report:
        Path(arguments.report).write_text(text + "\n", encoding="utf-8")
    return 1 if report["violation"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
