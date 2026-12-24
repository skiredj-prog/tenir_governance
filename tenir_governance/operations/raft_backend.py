"""Optional Raft adapter for development and test clusters on one host.

FM-20 (threat model) is open: this adapter refuses production, staging,
unspecified environments, addresses other than loopback and the multi-host
scope, whatever the release version. The replacement of the pickled PySyncObj
transport is implemented; it becomes usable across hosts only once the closure
gates recorded in ``tenir_governance.deployment_safety`` are met.

Architecture:
    - Budget state (capacity, reserved, committed) is replicated across all
      Raft members via @replicated operations.
    - The reservations registry (key → reservation_id → state) is replicated.
    - I8 is enforced when an operation is applied, in the same order on every
      member. If a member stops while an operation is in flight, the caller
      gets ERROR and the outcome is unknown until reconcile() resolves it.
    - get_state() is confirmed by a majority before it is answered. A member
      that cannot reach one raises instead of returning an old state.

What carries it:
    - raft_codec: closed, bounded message and command formats, no pickle
    - raft_store: durable log, vote and snapshot; one store per member
    - raft_transport: mutual TLS 1.3, one certificate per member
    - raft_link: checks of what an authenticated member says
    - raft_engine: the PySyncObj consensus algorithm, isolated from the rest

Intended properties (not production approval):
    C1 (safety): tested on local clusters and in deterministic simulation
    I8 (budget): enforced in the replicated state machine
    C2 (liveness): conditional on a healthy quorum
    C3 (fault tolerance): crash-stop, crash-recovery and partitions

Requirements:
    pip install "tenir-governance[raft]"

Limitations:
    - No byzantine fault tolerance: a member whose private key is stolen can
      disturb the cluster and submit operations until it is revoked
    - Network partitions: safety maintained, liveness requires quorum
    - The membership is fixed. A member that lost its store cannot rejoin
    - reconcile() depends on provider availability
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
from __future__ import annotations

import functools
import ipaddress
import os
import threading
import time
import uuid
from decimal import Decimal, InvalidOperation

# Re-use the result types from consensus_backend for interface compatibility
from tenir_governance.operations.budget import (
    _decimal_add,
    _decimal_subtract,
)
from tenir_governance.operations.consensus_backend import (
    ReservationResult,
    CommitResult,
    ReleaseResult,
    RefundResult,
    ReconciliationResult,
    ConsensusState,
)
from tenir_governance.operations.raft_codec import (
    RaftProtocolError,
    _checked_fields,
    _natural,
    dump_json,
    load_json,
    valid_text,
    validated_amount as _validated_amount,
)
from tenir_governance.operations.raft_engine import RaftNode, RaftUnavailable, replicated
from tenir_governance.operations.raft_transport import RaftNodeCredentials, TLSTransport
from tenir_governance.deployment_safety import (
    RAFT_PRODUCTION_DISABLED_MESSAGE,
    enforce_host_scope,
    runtime_environment,
)


# How long get_state() and reconcile() wait for a majority to confirm a read.
READ_TIMEOUT_SECONDS = 5.0


def _raft_loopback_address(address):
    """Accept only explicit loopback host:port endpoints, not remote DNS peers."""
    if not isinstance(address, str):
        return False
    host, sep, port = address.rpartition(":")
    if not sep or not port.isascii() or not port.isdecimal():
        return False
    if not 1 <= int(port) <= 65535:
        return False
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    elif ":" in host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _enforce_raft_dev_loopback(self_addr, other_addrs):
    """FM-20 boundary: reject unsafe nodes before anything is opened."""
    declared = {
        key: value.strip().lower()
        for key in ("TENIR_ENV", "ENVIRONMENT")
        if (value := os.environ.get(key)) is not None
    }
    if not declared or len(set(declared.values())) != 1 or any(
        value not in ("development", "test") for value in declared.values()
    ):
        raise RuntimeError(
            "FM-20: Raft requires explicitly declared development/test; "
            "missing, staging and production environments are prohibited."
        )
    scopes = {
        value.strip().lower().replace("_", "-")
        for key in ("HOST_SCOPE", "TENIR_HOST_SCOPE")
        if (value := os.environ.get(key)) is not None
    }
    if any(value != "single-host" for value in scopes):
        raise RuntimeError("FM-20: the multi-host scope is prohibited for Raft.")
    if not isinstance(other_addrs, (list, tuple)) or not _raft_loopback_address(self_addr) or any(
        not _raft_loopback_address(peer) for peer in other_addrs
    ):
        raise RuntimeError(
            "FM-20: Raft endpoints must use explicit loopback host:port "
            "addresses; remote and wildcard addresses are prohibited."
        )


# ---------------------------------------------------------------------------
# Snapshot of the replicated budget state
# ---------------------------------------------------------------------------

_HELD_STATES = ("RESERVED", "UNKNOWN")
_RESERVATION_STATES = (*_HELD_STATES, "COMMITTED", "RELEASED", "REFUNDED")
_RESERVATION_TIMES = ("committed_at_logical", "refunded_at_logical", "released_at_logical")


def _snapshot_total(value):
    """An accounting value: exact sums can be longer than any single amount."""
    if type(value) is not str or len(value) > 600:
        raise RaftProtocolError("expected a decimal string")
    try:
        total = Decimal(value)
    except InvalidOperation as exc:
        raise RaftProtocolError("expected a decimal string") from exc
    if not total.is_finite() or total < 0 or str(total) != value:
        raise RaftProtocolError("not a canonical non-negative decimal")
    return total


def _snapshot_state(value):
    if value not in _RESERVATION_STATES:
        raise RaftProtocolError("unknown reservation state")
    return value


def _snapshot_table(value, record, what):
    if type(value) is not dict:
        raise RaftProtocolError(f"{what} must be an object")
    return {valid_text(name): record(item) for name, item in value.items()}


def _snapshot_resource(value):
    return _checked_fields(value, {
        "capacity": _snapshot_total, "reserved": _snapshot_total, "committed": _snapshot_total,
    }, "resource")


def _snapshot_reservation(value):
    fields = {
        "key": valid_text, "amount": _snapshot_total, "resource_id": valid_text,
        "state": _snapshot_state, "created_at_logical": _natural,
    }
    if type(value) is dict:
        fields.update({name: _natural for name in _RESERVATION_TIMES if name in value})
    return _checked_fields(value, fields, "reservation")


def _snapshot_incident(value):
    return _checked_fields(value, {
        "code": valid_text, "reservation_id": valid_text,
        "previous_state": _snapshot_state, "logical_time": _natural,
    }, "incident")


def _snapshot_compensation(value):
    return _checked_fields(value, {
        "compensation_id": valid_text, "original_reservation_id": valid_text, "key": valid_text,
        "resource_id": valid_text, "amount": _snapshot_total, "status": valid_text,
        "reason": valid_text, "created_at_logical": _natural,
    }, "compensation")


def _snapshot_incidents(value):
    if type(value) is not list:
        raise RaftProtocolError("incidents must be a list")
    return [_snapshot_incident(item) for item in value]


def _encoded_table(records):
    # Record by record, so that a large state does not hold the interpreter
    # lock for the whole encoding while the member must keep answering.
    return b"{" + b",".join(
        dump_json(name) + b":" + dump_json({
            field: str(value) if isinstance(value, Decimal) else value
            for field, value in record.items()
        })
        for name, record in sorted(records.items())
    ) + b"}"


class _RaftStateMachine(RaftNode):
    """Replicated state machine for budget + reservations.

    All state-modifying methods are @replicated: calling one submits a command,
    and its body runs on every member when the command is applied. I8 is
    enforced there, in the same order everywhere. Refusals are return values.

    The state machine maintains:
    - _resources: {resource_id: {capacity, reserved, committed}}
    - _reservations: {reservation_id: {key, amount, resource_id, state, logical timestamps, ...}}
    - _key_index: {key: reservation_id} for fast idempotency lookup
    """

    def __init__(self, node_id, peer_ids, **options):
        # Before the engine starts: it may replay its log and a snapshot.
        self._resources = {}
        self._reservations = {}
        self._key_index = {}
        self._logical_clock = 0
        self._incidents = []
        self._compensations = {}
        super().__init__(node_id, peer_ids, **options)

    # --- Snapshots (see raft_store.ReplicatedState) ---

    def copy_state(self):
        with self._state_lock:
            return {
                "resources": {name: dict(record) for name, record in self._resources.items()},
                "reservations": {name: dict(record) for name, record in self._reservations.items()},
                "compensations": {name: dict(record) for name, record in self._compensations.items()},
                "incidents": [dict(record) for record in self._incidents],
                "logical_clock": self._logical_clock,
            }

    def encode_state(self, state):
        return b"".join((
            b'{"compensations":', _encoded_table(state["compensations"]),
            b',"incidents":', dump_json(state["incidents"]),
            b',"logical_clock":', dump_json(state["logical_clock"]),
            b',"reservations":', _encoded_table(state["reservations"]),
            b',"resources":', _encoded_table(state["resources"]),
            b"}",
        ))

    def decode_state(self, raw):
        """Validate a snapshot completely, including I8, before it is adopted."""
        state = _checked_fields(load_json(raw), {
            "compensations": lambda value: _snapshot_table(value, _snapshot_compensation, "compensations"),
            "incidents": _snapshot_incidents,
            "logical_clock": _natural,
            "reservations": lambda value: _snapshot_table(value, _snapshot_reservation, "reservations"),
            "resources": lambda value: _snapshot_table(value, _snapshot_resource, "resources"),
        }, "state")
        totals = {name: {"reserved": Decimal("0"), "committed": Decimal("0")} for name in state["resources"]}
        keys = {}
        try:
            for reservation_id, record in state["reservations"].items():
                if keys.setdefault(record["key"], reservation_id) != reservation_id:
                    raise RaftProtocolError("two reservations share an idempotency key")
                total = totals.get(record["resource_id"])
                if total is None:
                    raise RaftProtocolError("reservation refers to an unknown resource")
                column = (
                    "reserved" if record["state"] in _HELD_STATES
                    else "committed" if record["state"] == "COMMITTED" else None
                )
                if column is not None:
                    total[column] = _decimal_add(total[column], record["amount"])
            for name, resource in state["resources"].items():
                if (resource["reserved"], resource["committed"]) != (
                    totals[name]["reserved"], totals[name]["committed"],
                ):
                    raise RaftProtocolError("resource totals do not match its reservations")
                if _decimal_add(resource["reserved"], resource["committed"]) > resource["capacity"]:
                    raise RaftProtocolError("snapshot violates I8")
        except RaftProtocolError:
            raise
        except (InvalidOperation, ValueError) as exc:
            raise RaftProtocolError("snapshot contains unusable amounts") from exc
        state["key_index"] = keys
        return state

    def replace_state(self, state):
        with self._state_lock:
            self._resources = state["resources"]
            self._reservations = state["reservations"]
            self._key_index = state["key_index"]
            self._compensations = state["compensations"]
            self._incidents = state["incidents"]
            self._logical_clock = state["logical_clock"]

    @replicated
    def read_barrier(self):
        """Change nothing. Its place in the log orders a read after it."""
        return "CONFIRMED"

    def _tick_logical(self):
        """Advance the replicated logical clock deterministically."""
        self._logical_clock += 1
        return self._logical_clock

    def _record_incident(self, code, reservation_id, previous_state):
        self._incidents.append({
            "code": code, "reservation_id": reservation_id,
            "previous_state": previous_state, "logical_time": self._tick_logical(),
        })

    def _normalize_resource_values(self, resource):
        """Normalize accounting values restored from pre-Decimal journals."""
        values = {
            name: _validated_amount(resource.get(name), allow_zero=True)
            for name in ("capacity", "reserved", "committed")
        }
        if any(value is None for value in values.values()):
            return False
        if _decimal_add(values["reserved"], values["committed"]) > values["capacity"]:
            return False
        resource.update(values)
        return True

    def _normalize_reservation_amount(self, record):
        amount = _validated_amount(record.get("amount"), allow_zero=True)
        if amount is None:
            return None
        record["amount"] = amount
        return amount

    @replicated
    def register_resource(self, resource_id, capacity):
        """Register once; never reset an existing resource's accounting."""
        normalized = _validated_amount(capacity, allow_zero=True)
        if normalized is None:
            return "INVALID_CAPACITY"
        existing = self._resources.get(resource_id)
        if existing is not None:
            return "ALREADY_REGISTERED" if existing["capacity"] == normalized else "RESOURCE_CONFLICT"
        self._resources[resource_id] = {"capacity": normalized, "reserved": Decimal("0"), "committed": Decimal("0")}
        return "REGISTERED"

    @replicated
    def reserve(self, key, amount, resource_id, reservation_id, _legacy_timestamp=None):
        """Reserve budget for an idempotency key.

        The optional legacy timestamp is accepted for callers of the previous
        five-argument command and is never replicated: logical time is assigned
        when the command is applied.

        Returns: (status, reservation_id, amount_reserved)
        - RESERVED: reservation created or existing returned (idempotent)
        - INSUFFICIENT_BUDGET: not enough budget
        - DUPLICATE_KEY: key exists with different amount
        """
        normalized = _validated_amount(amount)
        if normalized is None:
            return ("INVALID_AMOUNT", None, None)
        if key in self._key_index:
            rid = self._key_index[key]
            rec = self._reservations.get(rid)
            if rec is None:
                return ("IDEMPOTENCY_INDEX_CORRUPTED", None, None)
            # Old journals may contain float accounting values. Normalize via
            # str() to avoid importing binary float artifacts into Decimal math.
            old_amount = _validated_amount(rec.get("amount"), allow_zero=True)
            if old_amount is None:
                return ("CORRUPT_RESERVATION_STATE", None, None)
            rec["amount"] = old_amount
            if old_amount == normalized and rec["resource_id"] == resource_id:
                return (rec["state"], rid, normalized)
            return ("DUPLICATE_KEY", None, None)
        res = self._resources.get(resource_id)
        if res is None:
            return ("UNKNOWN_RESOURCE", None, None)
        # Normalize persisted pre-Decimal state before arithmetic after upgrade.
        # Fail closed if any stored accounting value is invalid.
        if not self._normalize_resource_values(res):
            return ("CORRUPT_RESOURCE_STATE", None, None)
        if _decimal_add(_decimal_add(res["reserved"], res["committed"]), normalized) > res["capacity"]:
            return ("INSUFFICIENT_BUDGET", None, None)
        if reservation_id in self._reservations:
            return ("RESERVATION_ID_CONFLICT", None, None)
        self._reservations[reservation_id] = {
            "key": key, "amount": normalized, "resource_id": resource_id,
            "state": "RESERVED", "created_at_logical": self._tick_logical(),
        }
        self._key_index[key] = reservation_id
        res["reserved"] = _decimal_add(res["reserved"], normalized)
        return ("RESERVED", reservation_id, normalized)

    @replicated
    def commit(self, reservation_id):
        if reservation_id not in self._reservations:
            return "NOT_FOUND"
        rec = self._reservations[reservation_id]
        amount = self._normalize_reservation_amount(rec)
        if amount is None:
            return "CORRUPT_RESERVATION_STATE"
        if rec["state"] == "COMMITTED":
            return "ALREADY_COMMITTED"
        if rec["state"] != "RESERVED":
            return "INVALID_STATE"
        res = self._resources.get(rec["resource_id"])
        if res is None:
            return "ERROR"
        if not self._normalize_resource_values(res):
            return "CORRUPT_RESOURCE_STATE"
        if res["reserved"] < amount:
            return "INCONSISTENT_RESERVED_AMOUNT"
        res["reserved"] = _decimal_subtract(res["reserved"], amount)
        res["committed"] = _decimal_add(res["committed"], amount)
        rec["state"] = "COMMITTED"
        rec["committed_at_logical"] = self._tick_logical()
        return "COMMITTED"

    @replicated
    def refund(self, reservation_id):
        """Refund committed budget only after caller-side non-execution proof."""
        if reservation_id not in self._reservations:
            return "NOT_FOUND"
        rec = self._reservations[reservation_id]
        amount = self._normalize_reservation_amount(rec)
        if amount is None:
            return "CORRUPT_RESERVATION_STATE"
        if rec["state"] == "REFUNDED":
            return "ALREADY_REFUNDED"
        if rec["state"] != "COMMITTED":
            return "NOT_COMMITTED"
        res = self._resources.get(rec["resource_id"])
        if res is None:
            return "ERROR"
        if not self._normalize_resource_values(res):
            return "CORRUPT_RESOURCE_STATE"
        if res["committed"] < amount:
            return "INCONSISTENT_COMMITTED_AMOUNT"
        res["committed"] = _decimal_subtract(res["committed"], amount)
        rec["state"] = "REFUNDED"
        rec["refunded_at_logical"] = self._tick_logical()
        return "REFUNDED"

    @replicated
    def release(self, reservation_id):
        if reservation_id not in self._reservations:
            return "NOT_FOUND"
        rec = self._reservations[reservation_id]
        amount = self._normalize_reservation_amount(rec)
        if amount is None:
            return "CORRUPT_RESERVATION_STATE"
        if rec["state"] == "COMMITTED":
            return "ALREADY_COMMITTED"
        if rec["state"] != "RESERVED":
            # UNKNOWN is ambiguous; release requires verified RESERVED state.
            return "INVALID_STATE"
        res = self._resources.get(rec["resource_id"])
        if res is None:
            return "ERROR"
        if not self._normalize_resource_values(res):
            return "CORRUPT_RESOURCE_STATE"
        if rec["state"] in ("RESERVED", "UNKNOWN"):
            if res["reserved"] < amount:
                return "INCONSISTENT_RESERVED_AMOUNT"
            res["reserved"] = _decimal_subtract(res["reserved"], amount)
        rec["state"] = "RELEASED"
        rec["released_at_logical"] = self._tick_logical()
        return "RELEASED"

    @replicated
    def reconcile_commit(self, reservation_id):
        if reservation_id not in self._reservations:
            return "NOT_FOUND"
        rec = self._reservations[reservation_id]
        amount = self._normalize_reservation_amount(rec)
        if amount is None:
            return "CORRUPT_RESERVATION_STATE"
        if rec["state"] == "COMMITTED":
            return "ALREADY_COMMITTED"
        if rec["state"] != "RESERVED":
            if rec["state"] == "RELEASED":
                self._record_incident("LATE_EFFECT_AFTER_RELEASE", reservation_id, "RELEASED")
                compensation_id = f"compensation:{reservation_id}"
                if compensation_id not in self._compensations:
                    self._compensations[compensation_id] = {
                        "compensation_id": compensation_id,
                        "original_reservation_id": reservation_id,
                        "key": rec["key"],
                        "resource_id": rec["resource_id"],
                        "amount": amount,
                        "status": "REQUIRED",
                        "reason": "External effect confirmed after the reservation was released.",
                        "created_at_logical": self._tick_logical(),
                    }
                return "COMPENSATION_REQUIRED"
            return "INVALID_STATE"
        res = self._resources.get(rec["resource_id"])
        if res is None:
            return "ERROR"
        if not self._normalize_resource_values(res):
            return "CORRUPT_RESOURCE_STATE"
        if res["reserved"] < amount:
            self._record_incident("RESERVED_AMOUNT_MISSING", reservation_id, rec["state"])
            return "INCONSISTENT_RESERVED_AMOUNT"
        res["reserved"] = _decimal_subtract(res["reserved"], amount)
        res["committed"] = _decimal_add(res["committed"], amount)
        rec["state"] = "COMMITTED"
        rec["committed_at_logical"] = self._tick_logical()
        return "COMMITTED"

    @replicated
    def reconcile_release(self, reservation_id):
        if reservation_id not in self._reservations:
            return "NOT_FOUND"
        rec = self._reservations[reservation_id]
        amount = self._normalize_reservation_amount(rec)
        if amount is None:
            return "CORRUPT_RESERVATION_STATE"
        if rec["state"] == "COMMITTED":
            return "ALREADY_COMMITTED"
        if rec["state"] == "RELEASED":
            return "RELEASED"
        if rec["state"] not in ("RESERVED", "UNKNOWN"):
            return "INVALID_STATE"
        res = self._resources.get(rec["resource_id"])
        if res is None:
            return "ERROR"
        if not self._normalize_resource_values(res):
            return "CORRUPT_RESOURCE_STATE"
        if rec["state"] in ("RESERVED", "UNKNOWN"):
            if res["reserved"] < amount:
                return "INCONSISTENT_RESERVED_AMOUNT"
            res["reserved"] = _decimal_subtract(res["reserved"], amount)
        rec["state"] = "RELEASED"
        rec["released_at_logical"] = self._tick_logical()
        return "RELEASED"

    # --- Read-only methods (local, not replicated) ---

    def get_state_local(self, resource_id):
        """Return local state for a resource (no replication needed)."""
        with self._state_lock:
            return self._state_of(resource_id)

    def _state_of(self, resource_id):
        res = self._resources.get(resource_id)
        if res is None:
            return {
                "available": 0, "reserved": 0, "committed": 0, "capacity": 0,
                "reservations": [], "compensations": [],
            }

        reservations = [
            {
                "reservation_id": rid,
                "key": rec["key"],
                "amount": _validated_amount(rec["amount"], allow_zero=True),
                "state": rec["state"],
            }
            for rid, rec in self._reservations.items()
            if rec.get("resource_id") == resource_id
        ]
        compensations = [
            dict(record)
            for record in self._compensations.values()
            if record.get("resource_id") == resource_id
        ]

        # Expose exact decimal values; float conversion loses precision for
        # large capacities (e.g. 1e18 with a 0.1 reservation).
        try:
            capacity = Decimal(str(res["capacity"]))
            reserved = Decimal(str(res["reserved"]))
            committed = Decimal(str(res["committed"]))
            if not all(v.is_finite() and v >= 0 for v in (capacity, reserved, committed)):
                raise InvalidOperation
            if _decimal_add(reserved, committed) > capacity:
                raise InvalidOperation
            normalized_reservations = [
                {**record, "amount": Decimal(str(record["amount"]))}
                for record in reservations
            ]
        except (InvalidOperation, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError("Corrupt persisted Raft accounting state") from exc
        return {
            "available": _decimal_subtract(_decimal_subtract(capacity, reserved), committed),
            "reserved": reserved,
            "committed": committed,
            "capacity": capacity,
            "reservations": normalized_reservations,
            "compensations": compensations,
        }

    def find_by_key(self, key):
        """Find a reservation by idempotency key (local read)."""
        with self._state_lock:
            rid = self._key_index.get(key)
            record = self._reservations.get(rid)
            return (None, None) if rid is None else (rid, dict(record) if record else None)


class RaftConsensusBackend:
    """Raft ConsensusBackend for loopback development and test clusters.

    Every member runs its own process and store. FM-20 is open: production,
    other addresses than loopback and the multi-host scope are refused.

    Args:
        self_addr: address of this member (e.g., "localhost:5000"); it is also
            the identity its certificate must carry
        other_addrs: addresses of all other members; the membership is fixed
        store_dir: directory for the durable state of this member (required)
        provider_reconcile: callable(key) -> (effect_observed: bool|None)
        credentials: RaftNodeCredentials of this member (required)
    """

    def __init__(
        self, self_addr, other_addrs, store_dir=None, provider_reconcile=None, *,
        credentials=None, peer_auth_key=None,
    ):
        enforce_host_scope()
        if runtime_environment() == "production":
            raise RuntimeError(RAFT_PRODUCTION_DISABLED_MESSAGE)
        _enforce_raft_dev_loopback(self_addr, other_addrs)
        if peer_auth_key is not None:
            raise ValueError(
                "peer_auth_key is no longer accepted: a secret shared by all members "
                "identifies none of them. Pass credentials=RaftNodeCredentials(...)"
            )
        if not isinstance(credentials, RaftNodeCredentials):
            raise ValueError(
                "credentials=RaftNodeCredentials(...) is required: "
                "each Raft member authenticates with its own certificate"
            )
        if not store_dir:
            raise ValueError(
                "store_dir is required: a Raft member that forgets its vote and its "
                "log when it restarts can break the budget invariant"
            )

        self._self_addr = self_addr
        self._provider_reconcile = provider_reconcile
        self._lock = threading.Lock()
        self._raft = _RaftStateMachine(
            self_addr, list(other_addrs),
            cluster_id=credentials.cluster_id,
            store_dir=os.fspath(store_dir),
            transport=functools.partial(TLSTransport, credentials=credentials),
        )
        self._raft.start()

    def _get_leader_node(self):
        """Get the leader node address known to this member, if any."""
        leader = self._raft._getLeader()
        return None if leader is None else str(leader)

    def _is_my_state_current(self, reservation_id, timeout=5.0):
        """Wait until a reservation_id is visible in local replicated state."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if reservation_id in self._raft._reservations:
                return True
            time.sleep(0.1)
        return False

    def _confirm_read(self, timeout):
        """Return once a majority has confirmed that this member is up to date.

        Tries again after a leader change, since asking twice is harmless.
        Raises RaftUnavailable if there is no confirmation in time.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(deadline - time.monotonic(), 0)
            try:
                self._raft.read_barrier(timeout=min(remaining, 2.0))
                return
            except RaftUnavailable:
                if self._raft.fault is not None or remaining < 0.1:
                    raise
                time.sleep(0.05)

    def wait_ready(self, timeout=10.0):
        """Wait until a majority answers and this member has caught up with it."""
        try:
            self._confirm_read(timeout)
            return True
        except RaftUnavailable:
            return False

    def is_leader(self):
        """Check if this node is the Raft leader.

        A leader that has just been cut off from the majority still answers
        True until it notices, a few seconds later.
        """
        return self._raft.fault is None and self._raft._isLeader()

    def get_status(self):
        """Return the Raft, connection and storage status of this member."""
        status = self._raft.getStatus()
        status["fault"] = self._raft.fault
        status["snapshot_error"] = self._raft.store.snapshot_error
        status.update(self._raft.transport.status())
        return status

    def reload_credentials(self):
        """Read the certificate, key, trust bundle and revocation list again.

        Every connection is closed and authenticated again with the new
        material. If it is not usable, this raises and nothing changes.
        """
        self._raft.transport.reload_credentials()

    def register_resource(self, resource_id, capacity):
        """Register without overwriting existing accounting state."""
        normalized = _validated_amount(capacity, allow_zero=True)
        if normalized is None:
            return "INVALID_CAPACITY"
        return self._raft.register_resource(resource_id, normalized, sync=True, timeout=5.0)

    def reserve(self, key, amount, resource_id) -> ReservationResult:
        """Reserve budget for an idempotency key (replicated via Raft).

        The reservation_id and timestamp are generated client-side and passed
        as arguments to the replicated command. This ensures deterministic
        replication: all nodes store the same reservation_id, so commit/release
        from any node can find the reservation.

        I8 is enforced when the command is applied, in log order on every node.
        """
        normalized = _validated_amount(amount)
        if normalized is None:
            return ReservationResult(status="INVALID_AMOUNT")
        reservation_id = str(uuid.uuid4())
        try:
            result = self._raft.reserve(
                key, normalized, resource_id, reservation_id,
                sync=True, timeout=10.0
            )
            status, rid, amt = result
            return ReservationResult(status=status, reservation_id=rid, amount_reserved=amt)
        except Exception:
            return ReservationResult(status="ERROR")

    def commit(self, reservation_id) -> CommitResult:
        """Commit a reservation (replicated via Raft).

        On followers, sync=True may return NOT_FOUND if the reservation
        hasn't replicated to local state yet. We retry after waiting for
        replication to catch up.
        """
        for attempt in range(5):
            try:
                status = self._raft.commit(reservation_id, sync=True, timeout=10.0)
                if status == "NOT_FOUND" and attempt < 4:
                    # Reservation may not have replicated to this node yet.
                    # Wait for it, then retry.
                    self._is_my_state_current(reservation_id, timeout=3.0)
                    continue
                return CommitResult(status=status)
            except Exception:
                if attempt < 4:
                    time.sleep(0.2)
                else:
                    return CommitResult(status="ERROR")

    def refund(self, reservation_id) -> RefundResult:
        """Refund committed budget exactly once through the replicated log.

        The caller must have authoritative evidence of non-execution before
        invoking this operation. Raft supplies idempotent accounting, not that
        external evidence.
        """
        for attempt in range(5):
            try:
                status = self._raft.refund(reservation_id, sync=True, timeout=10.0)
                if status == "NOT_FOUND" and attempt < 4:
                    self._is_my_state_current(reservation_id, timeout=3.0)
                    continue
                return RefundResult(status=status)
            except Exception:
                if attempt < 4:
                    time.sleep(0.2)
                else:
                    return RefundResult(status="ERROR")

    def release(self, reservation_id) -> ReleaseResult:
        """Release a non-committed reservation (replicated via Raft).

        On followers, sync=True may return NOT_FOUND if the reservation
        hasn't replicated to local state yet. We retry after waiting for
        replication to catch up.
        """
        for attempt in range(5):
            try:
                status = self._raft.release(reservation_id, sync=True, timeout=10.0)
                if status == "NOT_FOUND" and attempt < 4:
                    self._is_my_state_current(reservation_id, timeout=3.0)
                    continue
                return ReleaseResult(status=status)
            except Exception:
                if attempt < 4:
                    time.sleep(0.2)
                else:
                    return ReleaseResult(status="ERROR")

    def reconcile(self, key) -> ReconciliationResult:
        """Reconcile an UNKNOWN operation by querying the provider.

        If provider_reconcile is None, returns UNRESOLVED.
        If provider returns True (effect observed), commits the reservation.
        If provider returns False (no effect), releases the reservation.
        If provider returns None (indeterminate), returns UNRESOLVED.
        """
        with self._lock:
            try:
                # This member may be behind, or cut off: NOT_FOUND and the
                # recorded state must be those of the cluster.
                self._confirm_read(READ_TIMEOUT_SECONDS)
            except RaftUnavailable:
                return ReconciliationResult(status="ERROR", effect_observed=None)
            rid, rec = self._raft.find_by_key(key)
            if rid is None or rec is None:
                return ReconciliationResult(status="NOT_FOUND")

            if rec["state"] == "COMMITTED":
                return ReconciliationResult(status="CONFIRMED", effect_observed=True)
            if rec["state"] == "RELEASED" and self._provider_reconcile is None:
                return ReconciliationResult(status="FAILED", effect_observed=False)
            if self._provider_reconcile is None:
                return ReconciliationResult(status="UNRESOLVED", effect_observed=None)

            try:
                effect_observed = self._provider_reconcile(key)
            except Exception:
                return ReconciliationResult(status="ERROR", effect_observed=None)

            if effect_observed is True:
                try:
                    status = self._raft.reconcile_commit(rid, sync=True, timeout=10.0)
                    if status in ("COMMITTED", "ALREADY_COMMITTED"):
                        return ReconciliationResult(status="CONFIRMED", effect_observed=True)
                    if status in ("RECONCILE_CONFLICT", "COMPENSATION_REQUIRED"):
                        compensation_id = f"compensation:{rid}" if status == "COMPENSATION_REQUIRED" else None
                        return ReconciliationResult(
                            status="RECONCILE_CONFLICT",
                            effect_observed=True,
                            compensation_id=compensation_id,
                        )
                    return ReconciliationResult(status="ERROR", effect_observed=True)
                except Exception:
                    return ReconciliationResult(status="ERROR", effect_observed=True)

            elif effect_observed is False:
                try:
                    status = self._raft.reconcile_release(rid, sync=True, timeout=10.0)
                    if status in ("RELEASED", "ALREADY_COMMITTED"):
                        if status == "ALREADY_COMMITTED":
                            return ReconciliationResult(status="CONFIRMED", effect_observed=True)
                        return ReconciliationResult(status="FAILED", effect_observed=False)
                    else:
                        return ReconciliationResult(status="ERROR", effect_observed=False)
                except Exception:
                    return ReconciliationResult(status="ERROR", effect_observed=False)

            else:
                return ReconciliationResult(status="UNRESOLVED", effect_observed=None)

    def get_state(self, resource_id) -> ConsensusState:
        """Return the current state, confirmed by a majority.

        The read takes a place in the replicated log and is answered once this
        member has applied everything before it: it is linearizable on every
        member. Raises RaftUnavailable if no majority confirms it in time, so
        an old state is never presented as the current one.
        """
        self._confirm_read(READ_TIMEOUT_SECONDS)
        state = self._raft.get_state_local(resource_id)
        return ConsensusState(
            available=state["available"],
            reserved=state["reserved"],
            committed=state["committed"],
            capacity=state["capacity"],
            reservations=state["reservations"],
            compensations=state.get("compensations", []),
        )

    def destroy(self):
        """Stop this member; its port and its store are free on return."""
        self._raft.destroy()
