"""What one Raft member may say to another, and what it accepts from it.

This layer sits between the authenticated connection and the PySyncObj engine.
The codec has already checked the shape of a frame; the rules below check its
meaning against the local log and translate it for the engine. They exist
because the engine trusts its peers and its transport completely:

* a leader that repeats entries (which the engine does whenever several of its
  messages are in flight) makes a follower cut the tail it has already
  acknowledged. Entries that are already in the log are recognized here and
  the log is cut only where it really conflicts;
* an acknowledgement carries no term, so one that arrives late could count for
  a later leadership. It carries one here, and is dropped if it is not current;
* a vote is counted without looking at who sent it. One vote per member and
  per term is counted here;
* a snapshot message moves the commit index over local entries that were never
  compared with the leader's. Here it never does, and a snapshot that is older
  than what this member has committed is answered but not installed;
* no peer can make a member cut or replace an entry it knows to be committed.

Raft tolerates members that stop, not members that lie. A malformed or
impossible message closes the connection, but an authenticated member that is
compromised can still disturb the cluster; see the threat model.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
from __future__ import annotations

from typing import Any, Callable, NamedTuple

from tenir_governance.operations.raft_codec import (
    MAX_ENTRIES_PER_FRAME,
    MAX_ENTRY_BYTES_PER_FRAME,
    LogEntry,
    RaftProtocolError,
    encode_frame,
)
from tenir_governance.operations.raft_store import RaftStore, SnapshotChunk

# A member that kept starting elections alone for years stays far below this.
MAX_TERM_STEP = 2 ** 32
# Tells the engine "no news about the commit index": entry 1 is always committed.
_COMMIT_UNCHANGED = 1


class _Reply(NamedTuple):
    accepted: bool
    next: int


class RaftLinkRules:
    """Translate between engine messages and frames, for every peer of a member."""

    def __init__(self, engine, store: RaftStore):
        self._engine = engine
        self._store = store
        self._reply: _Reply | None = None
        self._votes: dict[str, int] = {}

    # -- from the engine to a peer -------------------------------------------

    def outbound(self, message: dict[str, Any]) -> bytes:
        """Encode one engine message. An unknown one is a defect, not a frame."""
        kind = message["type"]
        if kind == "append_entries" and "prevLogIdx" in message and "transmission" not in message:
            return encode_frame(
                "append", term=message["term"], commit=message["commit_index"],
                prev_index=message["prevLogIdx"], prev_term=message["prevLogTerm"],
                entries=self._fitting(message["entries"]),
            )
        if kind == "append_entries" and "serialized" in message:
            chunk = message["serialized"]
            if chunk is None:
                return encode_frame("snapshot_wait", term=message["term"])
            return encode_frame(
                "snapshot", term=message["term"], index=chunk.index, index_term=chunk.index_term,
                size=chunk.size, data=chunk.data, first=chunk.first, last=chunk.last,
            )
        if kind == "next_node_idx":
            reply = _Reply(message["success"], message["next_node_idx"])
            if self._reply is not None:
                if self._reply.accepted is not reply.accepted:
                    raise RuntimeError("the engine and the link rules disagree on an append")
                reply = self._reply
            return encode_frame(
                "append_reply", term=self._engine.raftCurrentTerm,
                next=reply.next, accepted=reply.accepted,
            )
        if kind == "request_vote":
            return encode_frame(
                "vote_request", term=message["term"],
                last_index=message["last_log_index"], last_term=message["last_log_term"],
            )
        if kind == "response_vote":
            return encode_frame("vote_grant", term=message["term"])
        if kind == "apply_command" and "request_id" in message:
            return encode_frame(
                "submit", request=message["request_id"], command=message["command"],
            )
        if kind == "apply_command_response":
            if message.get("error") is not None:
                return encode_frame(
                    "submit_refused", request=message["request_id"], code=message["error"],
                )
            return encode_frame(
                "submit_accepted", request=message["request_id"],
                index=message["log_idx"], term=message["log_term"],
            )
        raise RuntimeError(f"the Raft engine produced an unexpected message: {kind}")

    @staticmethod
    def _fitting(entries) -> list[LogEntry]:
        """Keep the entries that fit in one frame. The peer asks for the others."""
        kept, size = [], 0
        for payload, index, term in entries[:MAX_ENTRIES_PER_FRAME]:
            size += len(payload)
            if kept and size > MAX_ENTRY_BYTES_PER_FRAME:
                break
            kept.append(LogEntry(index, term, payload))
        return kept

    # -- from a peer to the engine -------------------------------------------

    def inbound(
        self, peer: str, kind: str, fields: dict[str, Any],
        deliver: Callable[[dict[str, Any]], None],
    ) -> bytes | None:
        """Hand one validated frame to the engine; return a direct answer, if any."""
        term = fields.get("term", 0) if kind != "submit_accepted" else 0
        if term > self._engine.raftCurrentTerm + MAX_TERM_STEP:
            raise RaftProtocolError("implausible jump of the Raft term")
        if kind == "append":
            self._append(fields, deliver)
        elif kind == "append_reply":
            self._append_reply(fields, deliver)
        elif kind == "vote_request":
            if fields["last_term"] >= term:
                raise RaftProtocolError("candidate has a log entry from its own future")
            deliver({
                "type": "request_vote", "term": term,
                "last_log_index": fields["last_index"], "last_log_term": fields["last_term"],
            })
        elif kind == "vote_grant":
            if term == self._engine.raftCurrentTerm and self._votes.get(peer) != term:
                self._votes[peer] = term
                deliver({"type": "response_vote", "term": term})
        elif kind == "snapshot":
            return self._snapshot(peer, fields, deliver)
        elif kind == "snapshot_wait":
            self._presence(term, deliver)
        elif kind == "submit":
            deliver({
                "type": "apply_command", "request_id": fields["request"],
                "command": fields["command"],
            })
        elif kind == "submit_accepted":
            deliver({
                "type": "apply_command_response", "request_id": fields["request"],
                "log_idx": fields["index"], "log_term": fields["term"],
            })
        elif kind == "submit_refused":
            deliver({
                "type": "apply_command_response", "request_id": fields["request"],
                "error": fields["code"],
            })
        else:
            raise RaftProtocolError(f"unexpected {kind} frame")
        return None

    def _presence(self, term: int, deliver) -> None:
        """A live leader that has no log entry for us in this message."""
        if term >= self._engine.raftCurrentTerm:
            deliver({
                "type": "append_entries", "term": term,
                "commit_index": _COMMIT_UNCHANGED, "serialized": None,
            })

    def _append(self, fields: dict[str, Any], deliver) -> None:
        term, entries = fields["term"], fields["entries"]
        prev_index, prev_term = fields["prev_index"], fields["prev_term"]
        previous_term = prev_term
        for position, entry in enumerate(entries, start=1):
            if entry.index != prev_index + position or not previous_term <= entry.term <= term:
                raise RaftProtocolError("log entries are not consecutive")
            previous_term = entry.term
        if previous_term > term:
            raise RaftProtocolError("leader has a log entry from its own future")
        if term < self._engine.raftCurrentTerm:
            return  # a deposed leader; the current one will reach it
        if term == self._engine.raftCurrentTerm and self._engine._isLeader():
            raise RaftProtocolError("another member claims to lead our own term")
        store, commit = self._store, fields["commit"]
        end, committed = prev_index + len(entries), store.getRaftCommitIndex()
        local = store.entry_at(prev_index)
        if local is None or local.term != prev_term:
            if local is not None and prev_index <= committed:
                raise RaftProtocolError("leader disagrees with a committed entry")
            # The engine refuses. Every leader has what we know to be
            # committed: ask for what follows it.
            self._reply = _Reply(False, committed + 1)
        else:
            known = 0
            for entry in entries:
                ours = store.entry_at(entry.index)
                if ours is None or ours.term != entry.term:
                    break
                if ours.payload != entry.payload:
                    raise RaftProtocolError("two entries share an index and a term")
                known += 1
            if known < len(entries):
                if entries[known].index <= committed:
                    raise RaftProtocolError("leader would replace a committed entry")
                if known:
                    prev_index, prev_term = entries[known - 1].index, entries[known - 1].term
                entries = entries[known:]
            else:
                # Nothing new. Present it at the end of our log, where the
                # engine has nothing to cut, but claim and commit no more than
                # what the leader has just shown to be common.
                prev_index, prev_term = store.last_index, store.entry_at(store.last_index).term
                commit = min(commit, end)
                entries = []
            self._reply = _Reply(True, end + 1)
        try:
            deliver({
                "type": "append_entries", "term": term, "commit_index": commit,
                "prevLogIdx": prev_index, "prevLogTerm": prev_term,
                "entries": [(entry.payload, entry.index, entry.term) for entry in entries],
            })
        finally:
            self._reply = None

    def _append_reply(self, fields: dict[str, Any], deliver) -> None:
        if fields["term"] != self._engine.raftCurrentTerm or not self._engine._isLeader():
            return  # it answers a leadership that is over
        if fields["next"] > self._store.last_index + 1:
            raise RaftProtocolError("peer acknowledges entries that do not exist")
        deliver({
            "type": "next_node_idx", "next_node_idx": fields["next"],
            "success": fields["accepted"], "reset": not fields["accepted"],
        })

    def _snapshot(self, peer: str, fields: dict[str, Any], deliver) -> bytes | None:
        term = fields["term"]
        if fields["index_term"] > term:
            raise RaftProtocolError("snapshot comes from the future of its sender")
        if term < self._engine.raftCurrentTerm:
            return None
        if fields["index"] <= self._store.getRaftCommitIndex():
            self._presence(term, deliver)
            if not fields["last"]:
                return None
            return encode_frame(
                "append_reply", term=self._engine.raftCurrentTerm,
                next=fields["index"] + 1, accepted=True,
            )
        deliver({
            "type": "append_entries", "term": term, "commit_index": _COMMIT_UNCHANGED,
            "serialized": SnapshotChunk(
                fields["data"], fields["first"], fields["last"],
                fields["index"], fields["index_term"], fields["size"], peer,
            ),
        })
        return None
