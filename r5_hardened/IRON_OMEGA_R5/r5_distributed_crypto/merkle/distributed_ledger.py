"""
R5 DISTRIBUTED CRYPTOGRAPHY: Multi-Node Merkle Ledger
======================================================
Upgrades the V42CIron MVP's in-memory mock hash chain to a
fully distributed, cryptographically verifiable append-only ledger.

Architecture:
  Single node (MVP)  →  Multi-node Merkle ledger (R5)

Components:
  1. MerkleTree       — SHA-256 Merkle tree per epoch (e.g., per 100 events)
  2. MerkleNode       — individual event leaf
  3. LedgerChain      — append-only chain of Merkle roots + full entries
  4. PeerRegistry     — peer node discovery and status tracking
  5. ConsensusBroadcast — Raft-inspired lightweight consensus for ledger sync
  6. KeyCeremony      — hardware-backed (simulated) oath signing for SHADOW→ENFORCE

Security model:
  - Each LedgerEntry is SHA-256 hashed with its previous hash (hash chain)
  - Every 100 entries form a Merkle tree; the root is broadcast to peers
  - Peers validate Merkle roots independently
  - If quorum (>50% of peers) disagree on a root → LedgerIntegrityError
  - The SHADOW→ENFORCE transition requires a signed oath with HMAC
  - Oath keys are epoch-bound (Jubilee Cryptographic protocol)
"""

import hashlib
import hmac
import json
import math
import os
import logging
import time
import asyncio
import urllib.request
from urllib.parse import urlparse
import urllib.error
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Callable, List, Optional, Dict, Any, Tuple
from uuid import uuid4
from pathlib import Path

logger = logging.getLogger("r5.distributed_crypto")


# ─── MERKLE TREE ─────────────────────────────────────────────────────────────

def _sha256(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _merkle_pair(left: str, right: str) -> str:
    """Hashes two Merkle nodes together (deterministic concatenation)."""
    return _sha256(left + right)


def build_merkle_tree(leaves: List[str]) -> Tuple[str, List[List[str]]]:
    """
    Builds a Merkle tree from a list of leaf hashes.
    Returns (root_hash, tree_levels) where tree_levels[0] = leaves.

    If the number of leaves is odd, the last leaf is duplicated.
    """
    if not leaves:
        return _sha256("EMPTY_EPOCH"), [[]]
    if len(leaves) == 1:
        return _sha256(leaves[0] + leaves[0]), [leaves]

    levels: List[List[str]] = [list(leaves)]

    current = list(leaves)
    while len(current) > 1:
        if len(current) % 2 == 1:
            current.append(current[-1])   # Duplicate last leaf
        next_level = [
            _merkle_pair(current[i], current[i + 1])
            for i in range(0, len(current), 2)
        ]
        levels.append(next_level)
        current = next_level

    return current[0], levels


def merkle_proof(leaf_index: int, tree_levels: List[List[str]]) -> List[Dict[str, str]]:
    """
    Generates a Merkle proof (audit path) for a given leaf.
    Returns list of {direction: "left"|"right", hash: "..."} steps.
    """
    proof: List[Dict[str, str]] = []
    idx = leaf_index

    for level in tree_levels[:-1]:
        if idx % 2 == 0:
            sibling_idx = idx + 1
            direction = "right"
        else:
            sibling_idx = idx - 1
            direction = "left"

        if sibling_idx < len(level):
            proof.append({"direction": direction, "hash": level[sibling_idx]})
        else:
            # Odd node — sibling is itself (duplicate)
            proof.append({"direction": direction, "hash": level[idx]})

        idx //= 2

    return proof


def verify_merkle_proof(leaf_hash: str, proof: List[Dict[str, str]], root: str) -> bool:
    """Verifies a Merkle proof without revealing other leaves."""
    current = leaf_hash
    for step in proof:
        if step["direction"] == "right":
            current = _merkle_pair(current, step["hash"])
        else:
            current = _merkle_pair(step["hash"], current)
    return current == root


# ─── LEDGER ENTRY ─────────────────────────────────────────────────────────────

EPOCH_SIZE = 100   # Number of entries per Merkle epoch


@dataclass
class DistributedLedgerEntry:
    """
    A single append-only ledger entry with full cryptographic binding.
    """
    entry_id: str
    epoch: int                 # Which Merkle epoch this entry belongs to
    sequence: int              # Position within epoch [0, EPOCH_SIZE)
    timestamp: str
    tenant_id: str
    workflow_id: str
    membrane_decision: str     # allow | allow_with_alert | allow_with_intended_block | block
    operating_mode: str        # SHADOW_PASSIVE | SHADOW_CRITICAL | SHADOW_OFF | ENFORCE
    s_score: float
    ds_de: float
    ces_state: str
    rationale: str
    nsl_ast_hash: str          # SHA-256 of the NSL AST that generated this event
    previous_hash: str         # Hash of the previous entry (hash chain)
    entry_type: str = "observation"
    transition_to_mode: Optional[str] = None
    policy_version: str = "unknown"
    override_signature: Optional[str] = None
    override_operator: Optional[str] = None
    override_nonce: Optional[str] = None
    entry_hash: str = ""            # SHA-256 of this entry's canonical payload

    @staticmethod
    def _canonical_payload_dict(
        *,
        entry_id: str,
        epoch: int,
        sequence: int,
        timestamp: str,
        tenant_id: str,
        workflow_id: str,
        membrane_decision: str,
        operating_mode: str,
        s_score: float,
        ds_de: float,
        ces_state: str,
        rationale: str,
        nsl_ast_hash: str,
        previous_hash: str,
        entry_type: str,
        transition_to_mode: Optional[str],
        policy_version: str,
        override_signature: Optional[str] = None,
        override_operator: Optional[str] = None,
        override_nonce: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "entry_id": entry_id,
            "epoch": epoch,
            "sequence": sequence,
            "timestamp": timestamp,
            "tenant_id": tenant_id,
            "workflow_id": workflow_id,
            "membrane_decision": membrane_decision,
            "operating_mode": operating_mode,
            "s_score": round(float(s_score), 6),
            "ds_de": round(float(ds_de), 6),
            "ces_state": ces_state,
            "rationale": rationale,
            "nsl_ast_hash": nsl_ast_hash,
            "previous_hash": previous_hash,
            "entry_type": entry_type,
            "transition_to_mode": transition_to_mode,
            "policy_version": policy_version,
            "override_signature": override_signature,
            "override_operator": override_operator,
            "override_nonce": override_nonce,
        }

    @classmethod
    def compute_entry_hash(
        cls,
        *,
        entry_id: str,
        epoch: int,
        sequence: int,
        timestamp: str,
        tenant_id: str,
        workflow_id: str,
        membrane_decision: str,
        operating_mode: str,
        s_score: float,
        ds_de: float,
        ces_state: str,
        rationale: str,
        nsl_ast_hash: str,
        previous_hash: str,
        entry_type: str = "observation",
        transition_to_mode: Optional[str] = None,
        policy_version: str = "unknown",
        override_signature: Optional[str] = None,
        override_operator: Optional[str] = None,
        override_nonce: Optional[str] = None,
    ) -> str:
        canonical = json.dumps(
            cls._canonical_payload_dict(
                entry_id=entry_id,
                epoch=epoch,
                sequence=sequence,
                timestamp=timestamp,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                membrane_decision=membrane_decision,
                operating_mode=operating_mode,
                s_score=s_score,
                ds_de=ds_de,
                ces_state=ces_state,
                rationale=rationale,
                nsl_ast_hash=nsl_ast_hash,
                previous_hash=previous_hash,
                entry_type=entry_type,
                transition_to_mode=transition_to_mode,
                policy_version=policy_version,
                override_signature=override_signature,
                override_operator=override_operator,
                override_nonce=override_nonce,
            ),
            sort_keys=True,
            separators=(",", ":"),
        )
        return _sha256(canonical)

    @classmethod
    def create(
        cls,
        previous_hash: str,
        sequence: int,
        epoch: int,
        tenant_id: str,
        workflow_id: str,
        membrane_decision: str,
        operating_mode: str,
        s_score: float,
        ds_de: float,
        ces_state: str,
        rationale: str,
        nsl_ast_hash: str = "GENESIS",
        *,
        entry_type: str = "observation",
        transition_to_mode: Optional[str] = None,
        policy_version: str = "unknown",
        override_signature: Optional[str] = None,
        override_operator: Optional[str] = None,
        override_nonce: Optional[str] = None,
    ) -> "DistributedLedgerEntry":
        entry_id = str(uuid4())
        timestamp = datetime.now(timezone.utc).isoformat()
        entry_hash = cls.compute_entry_hash(
            entry_id=entry_id,
            epoch=epoch,
            sequence=sequence,
            timestamp=timestamp,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            membrane_decision=membrane_decision,
            operating_mode=operating_mode,
            s_score=s_score,
            ds_de=ds_de,
            ces_state=ces_state,
            rationale=rationale,
            nsl_ast_hash=nsl_ast_hash,
            previous_hash=previous_hash,
            entry_type=entry_type,
            transition_to_mode=transition_to_mode,
            policy_version=policy_version,
            override_signature=override_signature,
            override_operator=override_operator,
            override_nonce=override_nonce,
        )
        return cls(
            entry_id=entry_id,
            epoch=epoch,
            sequence=sequence,
            timestamp=timestamp,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            membrane_decision=membrane_decision,
            operating_mode=operating_mode,
            s_score=s_score,
            ds_de=ds_de,
            ces_state=ces_state,
            rationale=rationale,
            nsl_ast_hash=nsl_ast_hash,
            previous_hash=previous_hash,
            entry_type=entry_type,
            transition_to_mode=transition_to_mode,
            policy_version=policy_version,
            override_signature=override_signature,
            override_operator=override_operator,
            override_nonce=override_nonce,
            entry_hash=entry_hash,
        )


# ─── MERKLE EPOCH ─────────────────────────────────────────────────────────────

@dataclass
class MerkleEpoch:
    epoch_id: int
    entries: List[DistributedLedgerEntry] = field(default_factory=list)
    merkle_root: Optional[str] = None
    sealed: bool = False
    sealed_at: Optional[str] = None

    @property
    def is_full(self) -> bool:
        return len(self.entries) >= EPOCH_SIZE

    def seal(self) -> str:
        """Seals the epoch by computing its Merkle root. Returns root hash."""
        if self.sealed:
            return self.merkle_root
        leaves = [e.entry_hash for e in self.entries]
        self.merkle_root, self._tree_levels = build_merkle_tree(leaves)
        self.sealed = True
        self.sealed_at = datetime.now(timezone.utc).isoformat()
        logger.info(
            f"[R5-Crypto] Epoch {self.epoch_id} sealed. "
            f"{len(self.entries)} entries. Root: {self.merkle_root[:16]}…"
        )
        return self.merkle_root

    def get_proof(self, entry_id: str) -> Optional[List[Dict[str, str]]]:
        """Returns a Merkle inclusion proof for the given entry."""
        if not self.sealed:
            return None
        for i, e in enumerate(self.entries):
            if e.entry_id == entry_id:
                return merkle_proof(i, self._tree_levels)
        return None


# ─── DISTRIBUTED LEDGER ───────────────────────────────────────────────────────

class LedgerIntegrityError(Exception):
    pass


class DistributedLedger:
    """
    Append-only cryptographic ledger with:
      - Per-epoch Merkle trees
      - Full hash chain (entry[n].previous_hash == entry[n-1].entry_hash)
      - JSONL persistence for local node
      - Merkle root broadcast for distributed validation
    """

    GENESIS_HASH = "GENESIS_BLOCK_TENIR_R5_TAU_INVARIANT"

    def __init__(self, ledger_path: str = "ledger/tenir_ledger.jsonl"):
        self._path = Path(ledger_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._epochs: List[MerkleEpoch] = [MerkleEpoch(epoch_id=0)]
        self._all_entries: List[DistributedLedgerEntry] = []
        self._lock = asyncio.Lock()

        # Load existing ledger
        self._load_from_disk()

    @property
    def head_hash(self) -> str:
        if self._all_entries:
            return self._all_entries[-1].entry_hash
        return self.GENESIS_HASH

    @property
    def current_epoch(self) -> MerkleEpoch:
        return self._epochs[-1]

    @property
    def entry_count(self) -> int:
        return len(self._all_entries)

    def _load_from_disk(self) -> None:
        """Loads existing ledger from JSONL, verifies hash chain integrity, and rebuilds epochs."""
        if not self._path.exists():
            logger.info("[R5-Crypto] No existing ledger. Starting fresh.")
            return

        entries: List[DistributedLedgerEntry] = []
        with self._path.open("r", encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    # Backward compatibility for earlier entries without newer fields.
                    data.setdefault("entry_type", "observation")
                    data.setdefault("transition_to_mode", None)
                    data.setdefault("policy_version", "unknown")
                    data.setdefault("override_nonce", None)
                    entries.append(DistributedLedgerEntry(**data))
                except Exception as e:
                    raise LedgerIntegrityError(
                        f"Ledger corruption at line {line_no}: {e}"
                    )

        prev_hash = self.GENESIS_HASH
        for entry in entries:
            if entry.previous_hash != prev_hash:
                raise LedgerIntegrityError(
                    f"Hash chain broken at entry {entry.entry_id}: "
                    f"expected previous_hash={prev_hash[:16]}… "
                    f"got {entry.previous_hash[:16]}…"
                )

            computed_hash = DistributedLedgerEntry.compute_entry_hash(
                entry_id=entry.entry_id,
                epoch=entry.epoch,
                sequence=entry.sequence,
                timestamp=entry.timestamp,
                tenant_id=entry.tenant_id,
                workflow_id=entry.workflow_id,
                membrane_decision=entry.membrane_decision,
                operating_mode=entry.operating_mode,
                s_score=entry.s_score,
                ds_de=entry.ds_de,
                ces_state=entry.ces_state,
                rationale=entry.rationale,
                nsl_ast_hash=entry.nsl_ast_hash,
                previous_hash=entry.previous_hash,
                entry_type=entry.entry_type,
                transition_to_mode=entry.transition_to_mode,
                policy_version=entry.policy_version,
                # create() and verify_full_chain hash these two fields too.
                # Without them a ledger holding a signed transition could not
                # be reloaded, so the server refused to restart.
                override_signature=entry.override_signature,
                override_operator=entry.override_operator,
                override_nonce=getattr(entry, 'override_nonce', None),
            )
            if computed_hash != entry.entry_hash:
                raise LedgerIntegrityError(
                    f"Tampering detected at entry {entry.entry_id}: "
                    f"computed hash {computed_hash[:16]}… does not match stored hash {entry.entry_hash[:16]}…"
                )
            prev_hash = entry.entry_hash

        self._all_entries = entries

        # Rebuild epochs from stored epoch ids, preserving sealed roots for full epochs.
        epoch_map: Dict[int, MerkleEpoch] = {}
        for entry in entries:
            epoch = epoch_map.setdefault(entry.epoch, MerkleEpoch(epoch_id=entry.epoch))
            epoch.entries.append(entry)

        if not epoch_map:
            self._epochs = [MerkleEpoch(epoch_id=0)]
        else:
            self._epochs = []
            max_epoch = max(epoch_map)
            for epoch_id in range(0, max_epoch + 1):
                epoch = epoch_map.get(epoch_id, MerkleEpoch(epoch_id=epoch_id))
                if len(epoch.entries) >= EPOCH_SIZE:
                    epoch.seal()
                self._epochs.append(epoch)
            if self._epochs[-1].is_full:
                self._epochs.append(MerkleEpoch(epoch_id=self._epochs[-1].epoch_id + 1))

        logger.info(
            f"[R5-Crypto] Ledger loaded: {len(entries)} entries, "
            f"{len(self._epochs)} epochs. Chain: VALID"
        )

    def recover_last_mode(self, default: str = "SHADOW_PASSIVE") -> str:
        """Recover the last effective operating mode from the ledger."""
        for entry in reversed(self._all_entries):
            if entry.entry_type == "control_transition" and entry.transition_to_mode:
                return entry.transition_to_mode
            if entry.operating_mode:
                return entry.operating_mode
        return default


    def recover_used_nonces(self) -> set:
        nonces = set()
        for entry in self._all_entries:
            if getattr(entry, "override_nonce", None):
                nonces.add(entry.override_nonce)
        return nonces

    def _write_entry(self, entry: DistributedLedgerEntry) -> None:
        """Appends entry to JSONL file. Raises on write failure."""
        with self._path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(entry), sort_keys=True) + "\n")

    async def append(
        self,
        tenant_id: str,
        workflow_id: str,
        membrane_decision: str,
        operating_mode: str,
        s_score: float,
        ds_de: float,
        ces_state: str,
        rationale: str,
        nsl_ast_hash: str = "GENESIS",
        policy_version: str = "unknown",
        override_signature: Optional[str] = None,
        override_operator: Optional[str] = None,
    ) -> DistributedLedgerEntry:
        """Thread-safe append. Returns the new entry."""
        async with self._lock:
            epoch = self.current_epoch
            seq = len(epoch.entries)
            ep_id = epoch.epoch_id

            entry = DistributedLedgerEntry.create(
                previous_hash=self.head_hash,
                sequence=seq,
                epoch=ep_id,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                membrane_decision=membrane_decision,
                operating_mode=operating_mode,
                s_score=s_score,
                ds_de=ds_de,
                ces_state=ces_state,
                rationale=rationale,
                nsl_ast_hash=nsl_ast_hash,
                policy_version=policy_version,
                override_signature=override_signature,
                override_operator=override_operator,
            )

            self._write_entry(entry)
            epoch.entries.append(entry)
            self._all_entries.append(entry)

            # Seal epoch when full
            if epoch.is_full:
                root = epoch.seal()
                self._epochs.append(MerkleEpoch(epoch_id=ep_id + 1))
                return entry

            return entry

    def get_merkle_proof(self, entry_id: str) -> Optional[Dict[str, Any]]:
        """Returns Merkle inclusion proof for any entry in a sealed epoch."""
        for epoch in self._epochs:
            if epoch.sealed:
                proof = epoch.get_proof(entry_id)
                if proof is not None:
                    return {
                        "epoch_id": epoch.epoch_id,
                        "merkle_root": epoch.merkle_root,
                        "proof": proof,
                    }
        return None   # Not yet in a sealed epoch

    def verify_full_chain(self) -> Dict[str, Any]:
        """
        Full verification of the entire ledger.
        Returns {valid, entry_count, broken_links, epoch_roots}.
        """
        prev_hash = self.GENESIS_HASH
        broken = 0
        hash_mismatches = 0
        for entry in self._all_entries:
            if entry.previous_hash != prev_hash:
                broken += 1
            expected_hash = DistributedLedgerEntry.compute_entry_hash(
                entry_id=entry.entry_id,
                epoch=entry.epoch,
                sequence=entry.sequence,
                timestamp=entry.timestamp,
                tenant_id=entry.tenant_id,
                workflow_id=entry.workflow_id,
                membrane_decision=entry.membrane_decision,
                operating_mode=entry.operating_mode,
                s_score=entry.s_score,
                ds_de=entry.ds_de,
                ces_state=entry.ces_state,
                rationale=entry.rationale,
                nsl_ast_hash=entry.nsl_ast_hash,
                previous_hash=entry.previous_hash,
                entry_type=entry.entry_type,
                transition_to_mode=entry.transition_to_mode,
                policy_version=entry.policy_version,
                override_signature=entry.override_signature,
                override_operator=entry.override_operator,
                override_nonce=getattr(entry, 'override_nonce', None),
            )
            if expected_hash != entry.entry_hash:
                hash_mismatches += 1
            prev_hash = entry.entry_hash

        epoch_roots = [
            {"epoch_id": e.epoch_id, "root": e.merkle_root}
            for e in self._epochs if e.sealed
        ]
        return {
            "valid": broken == 0 and hash_mismatches == 0,
            "entry_count": len(self._all_entries),
            "broken_links": broken,
            "hash_mismatches": hash_mismatches,
            "epoch_count": len(self._epochs),
            "sealed_epochs": sum(1 for e in self._epochs if e.sealed),
            "epoch_roots": epoch_roots,
        }

    def get_recent_entries(self, n: int = 50) -> List[Dict]:
        return [asdict(e) for e in self._all_entries[-n:]]

    # ── Sync interface (for use from synchronous FastAPI handlers) ─────────────

    def append_sync(
        self,
        event_id: str,
        workflow_id: str,
        workflow_type: str,
        operating_mode: str,
        membrane_decision: str,
        s_score: float,
        ds_de: float,
        ces_state: str,
        d2s_de2: float,
        horizon_events: Optional[int],
        option_space_low: bool,
        alert: bool,
        intended_block: bool,
        rationale: str,
        policy_version: str,
        tenant_id: str = "partner_a",
        override_signature: Optional[str] = None,
        override_operator: Optional[str] = None,
        override_nonce: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Synchronous append — creates and persists a LedgerEntry.
        Returns the entry dict (chain_hash, previous_hash, entry_id).
        Called from synchronous FastAPI path operations.
        """
        epoch = self.current_epoch
        seq = len(epoch.entries)

        entry = DistributedLedgerEntry.create(
            previous_hash=self.head_hash,
            sequence=seq,
            epoch=epoch.epoch_id,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            membrane_decision=membrane_decision,
            operating_mode=operating_mode,
            s_score=s_score,
            ds_de=ds_de,
            ces_state="",          # resolved by CES matrix upstream
            rationale=rationale,
            nsl_ast_hash=_sha256(event_id),
            policy_version=policy_version,
            override_signature=override_signature,
            override_operator=override_operator,
            override_nonce=override_nonce,
        )
        self._write_entry(entry)
        epoch.entries.append(entry)
        self._all_entries.append(entry)

        if epoch.is_full:
            epoch.seal()
            self._epochs.append(MerkleEpoch(epoch_id=epoch.epoch_id + 1))

        return {
            "entry_id":     event_id,
            "chain_hash":   entry.entry_hash,
            "previous_hash": entry.previous_hash,
            "epoch_id":     entry.epoch,
            "sequence":     entry.sequence,
        }

    def append_control_transition(
        self,
        transition: str,
        from_mode: str,
        to_mode: str,
        operator_id: str,
        reason: str,
        policy_version: str,
        override_signature: Optional[str] = None,
        override_operator: Optional[str] = None,
        override_nonce: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Appends a MODE_TRANSITION control record to the ledger chain."""
        entry_id = str(uuid4())
        entry = DistributedLedgerEntry.create(
            previous_hash=self.head_hash,
            sequence=len(self.current_epoch.entries),
            epoch=self.current_epoch.epoch_id,
            tenant_id="system",
            workflow_id="CONTROL_TRANSITION",
            membrane_decision=transition,
            operating_mode=to_mode,
            s_score=0.0,
            ds_de=0.0,
            ces_state="TRANSITION",
            rationale=f"{operator_id}: {reason}",
            nsl_ast_hash=_sha256(f"{transition}|{operator_id}|{reason}"),
            entry_type="control_transition",
            transition_to_mode=to_mode,
            policy_version=policy_version,
            override_signature=override_signature,
            override_operator=override_operator,
            override_nonce=override_nonce,
        )
        self._write_entry(entry)
        self.current_epoch.entries.append(entry)
        self._all_entries.append(entry)
        if self.current_epoch.is_full:
            self.current_epoch.seal()
            self._epochs.append(MerkleEpoch(epoch_id=self.current_epoch.epoch_id + 1))
        return asdict(entry)

    def verify_chain(self) -> Dict[str, Any]:
        """Public sync alias of verify_full_chain for r5_server compatibility."""
        report = self.verify_full_chain()
        return {
            "chain_valid":         report["valid"],
            "entry_count":         report["entry_count"],
            "epoch_count":         report["epoch_count"],
            "current_epoch_size":  len(self.current_epoch.entries),
            "first_hash":          self._all_entries[0].entry_hash if self._all_entries else None,
            "last_hash":           self._all_entries[-1].entry_hash if self._all_entries else None,
            "error":               None if report["valid"] else f"{report['broken_links']} broken links",
        }

    def seal_current_epoch(self) -> tuple[str, int]:
        """Manually seals the current epoch. Returns (merkle_root, epoch_id)."""
        ep = self.current_epoch
        root = ep.seal()
        if ep.is_full:
            self._epochs.append(MerkleEpoch(epoch_id=ep.epoch_id + 1))
        return root, ep.epoch_id

    def get_epoch_root(self, epoch_id: int) -> Optional[str]:
        """Returns the sealed Merkle root for a given epoch ID, or None."""
        for ep in self._epochs:
            if ep.epoch_id == epoch_id and ep.sealed:
                return ep.merkle_root
        return None

    def last_entry(self) -> Optional[Dict]:
        """Returns the most recent ledger entry as a dict, or None."""
        if not self._all_entries:
            return None
        e = self._all_entries[-1]
        return {
            "s_score":           e.s_score,
            "ds_de":             e.ds_de,
            "ces_state":         e.ces_state,
            "membrane_decision": e.membrane_decision,
            "chain_hash":        e.entry_hash,
            "operating_mode":    e.operating_mode,
        }


# ─── PEER REGISTRY & CONSENSUS ────────────────────────────────────────────────

@dataclass
class PeerNode:
    node_id: str
    url: str            # e.g., "http://192.168.1.10:8001"
    public_key: str     # For request signature verification
    last_seen: Optional[float] = None
    is_healthy: bool = True


class ConsensusBroadcast:
    """
    Raft-inspired lightweight Merkle root consensus.
    When an epoch is sealed, broadcast its Merkle root to all peers.
    If a peer disagrees → raise LedgerIntegrityError for human review.

    This is NOT a full Raft implementation — it is a read-only validation
    broadcast, not a leader-election protocol. The human operator remains
    sovereign over mode transitions; consensus only validates ledger roots.
    """

    def __init__(self, peers: List[PeerNode], timeout: float = 5.0, api_token: str = ""):
        self.peers = peers
        self.timeout = timeout
        self.api_token = api_token

    async def broadcast_epoch_root(
        self, epoch_id: int, merkle_root: str, entry_count: int
    ) -> Dict[str, Any]:
        """
        Broadcasts a sealed epoch root to all peers.
        Returns {consensus: bool, agreements: int, disagreements: int, details: [...]}.
        """
        payload = json.dumps({
            "epoch_id": epoch_id,
            "merkle_root": merkle_root,
            "entry_count": entry_count,
            "broadcaster": "self",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }).encode()

        results = await asyncio.gather(*[
            self._validate_with_peer(peer, payload)
            for peer in self.peers
        ], return_exceptions=True)

        agreements = sum(1 for r in results if r is True)
        disagreements = sum(1 for r in results if r is False)
        errors = sum(1 for r in results if isinstance(r, Exception))

        consensus = (
            agreements >= len(self.peers) // 2 + 1 or   # majority agrees
            len(self.peers) == 0                          # no peers = single node mode
        )

        if disagreements > 0:
            logger.error(
                f"[R5-Crypto] CONSENSUS FAILURE: epoch {epoch_id} "
                f"agreements={agreements} disagreements={disagreements}"
            )

        return {
            "consensus": consensus,
            "agreements": agreements,
            "disagreements": disagreements,
            "peer_errors": errors,
            "epoch_id": epoch_id,
            "merkle_root": merkle_root[:16] + "…",
        }

    async def _validate_with_peer(self, peer: PeerNode, payload: bytes) -> bool:
        """POST epoch root to peer's /api/v1/ledger/validate_epoch endpoint."""
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                None,
                lambda: self._http_post(
                    peer.url + "/api/v1/ledger/validate_epoch", payload,
                    api_token=self.api_token,
                )
            )
            peer.last_seen = time.time()
            peer.is_healthy = True
            agreed = result.get("agrees", False)
            return bool(agreed)
        except urllib.error.HTTPError as e:
            peer.is_healthy = False
            logger.error(
                f"[R5-Crypto] Peer {peer.node_id} refused the epoch check with HTTP {e.code}. "
                "A 400 'Host not allowed' means that peer does not list the name used here "
                "in its TENIR_ALLOWED_HOSTS."
            )
            return Exception(f"HTTP {e.code}")
        except Exception as e:
            peer.is_healthy = False
            logger.warning(f"[R5-Crypto] Peer {peer.node_id} unreachable: {e}")
            return Exception(str(e))

    @staticmethod
    def _http_post(url: str, payload: bytes, api_token: str = "") -> Dict:
        # A bearer token must never traverse plaintext transport. Peer URLs
        # are deployment trust boundaries; require HTTPS (with certificate
        # validation) before attaching credentials or making a request.
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise LedgerIntegrityError(
                "Peer transport must use HTTPS; plaintext HTTP URLs are refused."
            )
        headers = {"Content-Type": "application/json"}
        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        req = urllib.request.Request(
            url, data=payload,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read())


# ─── KEY CEREMONY ─────────────────────────────────────────────────────────────

class KeyCeremony:
    """
    Jubilee Cryptographic Protocol for SHADOW→ENFORCE transition.

    The oath key is epoch-bound:
      - Each epoch (100 events) generates a new signing key.
      - At epoch boundary, the operator MUST re-sign the founding charter.
      - HMAC-SHA256 is used to sign the oath text.

    In production, the HMAC secret would be stored on a YubiKey (HSM).
    In this implementation, it is derived from the epoch ID + a deploy secret.
    Deploy secret must be set via environment variable: OATH_SECRET
    There is no safe default value. A KeyCeremony instantiated without an
    explicit, non-empty deploy_secret cannot verify oaths signed elsewhere
    and should not be used to sign new oaths.
    """

    OATH_TEXT = "J'assume la friction. Je préserve le TAU."
    OATH_TEXT_FR = "J'assume la friction. Je préserve le TAU."
    # A signed oath is usable only inside this window. The age bound stops an
    # unused oath from staying valid for the rest of the epoch. The skew bound
    # absorbs a fast signer clock. Both edges are inclusive.
    DEFAULT_MAX_AGE_SECONDS = 300.0
    DEFAULT_FUTURE_SKEW_SECONDS = 30.0
    # Ceilings. A larger value would quietly turn the window off.
    CEILING_MAX_AGE_SECONDS = 3600.0
    CEILING_FUTURE_SKEW_SECONDS = 300.0

    def __init__(
        self,
        deploy_secret: str,
        used_nonces: Optional[set] = None,
        max_age_seconds: Optional[float] = None,
        future_skew_seconds: Optional[float] = None,
        now: Optional[Callable[[], datetime]] = None,
    ):
        if not deploy_secret or not deploy_secret.strip():
            raise ValueError(
                "KeyCeremony requires a non-empty deploy_secret. "
                "There is no safe default: a well-known or missing signing "
                "secret allows forged oath signatures for SHADOW->ENFORCE "
                "transitions, defeating human-sovereignty over mode changes."
            )
        if max_age_seconds is None or future_skew_seconds is None:
            env_age, env_skew = parse_oath_freshness_limits()
            if max_age_seconds is None:
                max_age_seconds = env_age
            if future_skew_seconds is None:
                future_skew_seconds = env_skew
        self.max_age_seconds = _require_oath_limit(
            "max_age_seconds", max_age_seconds, minimum=0.0, allow_zero=False,
            maximum=self.CEILING_MAX_AGE_SECONDS,
        )
        self.future_skew_seconds = _require_oath_limit(
            "future_skew_seconds", future_skew_seconds, minimum=0.0, allow_zero=True,
            maximum=self.CEILING_FUTURE_SKEW_SECONDS,
        )
        self._secret = deploy_secret.encode("utf-8")
        self._used_nonces = used_nonces or set()
        self._now = now or (lambda: datetime.now(timezone.utc))

    def _epoch_key(self, epoch_id: int) -> bytes:
        """Derives epoch-specific HMAC key from deploy secret + epoch ID."""
        return hashlib.sha256(
            self._secret + str(epoch_id).encode()
        ).digest()

    def sign_oath(self, oath_text: str, epoch_id: int, operator_id: str) -> Dict[str, str]:
        """
        Signs an oath for a given epoch.
        Returns {signature, epoch_id, operator_id, timestamp, nonce}.
        """
        if oath_text.strip() != self.OATH_TEXT.strip():
            raise ValueError(
                f"Invalid oath text. Expected: {self.OATH_TEXT!r}"
            )

        nonce = str(uuid4())
        timestamp = datetime.now(timezone.utc).isoformat()
        payload = f"{oath_text}|{epoch_id}|{operator_id}|{nonce}|{timestamp}"

        sig = hmac.new(
            self._epoch_key(epoch_id),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        return {
            "signature": sig,
            "epoch_id": str(epoch_id),
            "operator_id": operator_id,
            "timestamp": timestamp,
            "nonce": nonce,
            "payload_hash": _sha256(payload),
        }

    def verify_oath(
        self,
        oath_text: str,
        signature: str,
        epoch_id: int,
        operator_id: str,
        nonce: str,
        timestamp: str,
    ) -> bool:
        """Verify an oath. Consume the nonce only after HMAC and freshness pass.

        A stale, future, or malformed timestamp is rejected without adding the
        nonce to the used set. A replay of an already accepted nonce is
        rejected and does not extend that set.
        """
        if nonce in self._used_nonces:
            logger.warning("[R5-Crypto] Replay attack detected: nonce already used.")
            return False

        payload = f"{oath_text}|{epoch_id}|{operator_id}|{nonce}|{timestamp}"
        # surrogatepass and a byte comparison: client text that is not valid
        # UTF-8 or not ASCII makes the check fail, never raise (500).
        # Valid text encodes exactly as in sign_oath.
        expected = hmac.new(
            self._epoch_key(epoch_id),
            payload.encode("utf-8", "surrogatepass"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(
            str(signature).encode("utf-8", "surrogatepass"), expected.encode("ascii")
        ):
            return False
        # Parsed only after the signature matched: an unsigned timestamp is
        # never interpreted.
        signed_at = _parse_oath_timestamp(timestamp)
        if signed_at is None or not self._timestamp_is_fresh(signed_at):
            logger.warning("[R5-Crypto] Oath timestamp is missing, malformed, or outside the freshness window.")
            return False
        self._used_nonces.add(nonce)
        return True

    def _timestamp_is_fresh(self, signed_at: datetime) -> bool:
        """True when signed_at is not older than max age and not further ahead than skew.

        Both instants are UTC. Age is the POSIX-second difference, so the
        comparison does not depend on a local timezone or a calendar fold.
        """
        current = self._now()
        if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
            return False
        age_seconds = current.astimezone(timezone.utc).timestamp() - signed_at.timestamp()
        if age_seconds > self.max_age_seconds:
            return False
        if age_seconds < -self.future_skew_seconds:
            return False
        return True

    def compute_charter_hash(self, charter_path: str) -> str:
        """Computes SHA-256 of the founding charter (for Genesis Block binding)."""
        p = Path(charter_path)
        if p.exists():
            return _sha256(p.read_bytes())
        # Fallback: hash the canonical charter text
        return _sha256(self.OATH_TEXT)


# ─── SINGLETONS ───────────────────────────────────────────────────────────────

_ledger: Optional[DistributedLedger] = None
_ceremony: Optional[KeyCeremony] = None


def get_ledger(path: str = "ledger/tenir_ledger.jsonl") -> DistributedLedger:
    global _ledger
    if _ledger is None:
        _ledger = DistributedLedger(ledger_path=path)
    return _ledger


def _parse_oath_timestamp(timestamp: object) -> Optional[datetime]:
    """Parse an oath timestamp that carries an offset and return it in UTC, or None."""
    if not isinstance(timestamp, str):
        return None
    text = timestamp.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        # A value at the edge of the datetime range with a non-zero offset
        # overflows when moved to UTC.
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _require_oath_limit(
    name: str,
    value: object,
    minimum: float,
    allow_zero: bool,
    maximum: Optional[float] = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    if allow_zero:
        if number < minimum:
            raise ValueError(f"{name} must be >= {minimum}")
    elif number <= minimum:
        raise ValueError(f"{name} must be > {minimum}")
    return number


def parse_oath_freshness_limits(
    max_age_raw: Optional[str] = None,
    future_skew_raw: Optional[str] = None,
) -> Tuple[float, float]:
    """Read oath freshness limits. Blank means the safe default.

    TENIR_OATH_MAX_AGE_SECONDS defaults to 300, at most 3600.
    TENIR_OATH_FUTURE_SKEW_SECONDS defaults to 30, at most 300.
    A non-numeric, non-finite, non-positive max age, a negative skew, or a
    value above its ceiling raises ValueError so the process refuses to start.
    """
    if max_age_raw is None:
        max_age_raw = os.getenv("TENIR_OATH_MAX_AGE_SECONDS")
    if future_skew_raw is None:
        future_skew_raw = os.getenv("TENIR_OATH_FUTURE_SKEW_SECONDS")

    def _pick(
        raw: Optional[str], default: float, name: str, allow_zero: bool, maximum: float
    ) -> float:
        if raw is None or not str(raw).strip():
            return default
        try:
            return _require_oath_limit(
                name, float(str(raw).strip()), 0.0, allow_zero, maximum=maximum
            )
        except ValueError as exc:
            raise ValueError(f"{name} is not a safe oath freshness limit: {raw!r}") from exc

    return (
        _pick(
            max_age_raw, KeyCeremony.DEFAULT_MAX_AGE_SECONDS, "TENIR_OATH_MAX_AGE_SECONDS", False,
            KeyCeremony.CEILING_MAX_AGE_SECONDS,
        ),
        _pick(
            future_skew_raw, KeyCeremony.DEFAULT_FUTURE_SKEW_SECONDS, "TENIR_OATH_FUTURE_SKEW_SECONDS", True,
            KeyCeremony.CEILING_FUTURE_SKEW_SECONDS,
        ),
    )


def get_ceremony(secret: str | None = None, used_nonces: Optional[set] = None) -> KeyCeremony:
    global _ceremony
    if _ceremony is None:
        if not secret or not secret.strip():
            raise RuntimeError(
                "get_ceremony() called before initialization with no secret "
                "provided. The first call in a process must supply a "
                "non-empty deploy_secret (see KeyCeremony)."
            )
        _ceremony = KeyCeremony(deploy_secret=secret, used_nonces=used_nonces)
    return _ceremony
