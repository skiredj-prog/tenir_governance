"""Closed, bounded formats for the Raft backend (FM-20 correction).

Everything a Raft node reads from a peer or from its own disk goes through this
module. The formats are JSON with a closed set of message types, a closed set
of replicated operations, exact key sets, typed fields and explicit limits.
Nothing is ever unpickled: a value that does not match its schema is refused
before it reaches the consensus engine, the durable log or the state machine.

Two layers are defined here:

* the *log payload*, i.e. the bytes of one replicated entry, either the Raft
  no-op or one budget command. A command has exactly one valid encoding: the
  decoder re-encodes what it read and refuses any other spelling, so every
  member stores the same bytes for the same entry;
* the *frame*, i.e. one message between two authenticated members.

This module has no I/O and no dependency outside the standard library.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
from __future__ import annotations

import base64
import binascii
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, NamedTuple


# The protocol version is negotiated by TLS (ALPN). A change that an older
# member could misread needs a new identifier, never a silent reinterpretation.
PROTOCOL_V1 = "tenir-raft/1"
COMMAND_VERSION = 1

MAX_AMOUNT = Decimal("1000000000000000000")
MAX_INTEGER = 2 ** 53 - 1            # exact in every JSON implementation
MAX_TEXT_CHARS = 1024
MAX_COMMAND_BYTES = 16 * 1024
MAX_ENTRIES_PER_FRAME = 2048
MAX_ENTRY_BYTES_PER_FRAME = 256 * 1024
MAX_SNAPSHOT_CHUNK_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
MAX_FRAME_BYTES = 1024 * 1024
MAX_HELLO_BYTES = 4 * 1024

NOOP_PAYLOAD = b"\x01"
_COMMAND_PREFIX = b"\x00"

_CLUSTER_ID = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?")
_STORE_ID = re.compile(r"[0-9a-f]{32}")


class RaftProtocolError(ValueError):
    """A peer message, log record or snapshot does not match its schema."""


class Command(NamedTuple):
    """One replicated budget operation, already validated."""

    op: str
    args: dict[str, str]


class LogEntry(NamedTuple):
    """One replicated log entry. ``payload`` is a validated log payload."""

    index: int
    term: int
    payload: bytes


# ---------------------------------------------------------------------------
# Strict JSON
# ---------------------------------------------------------------------------

def _refuse_constant(name: str):
    raise RaftProtocolError(f"non-finite number {name} is not allowed")


def _refuse_float(_text: str):
    raise RaftProtocolError("floating-point numbers are not allowed")


def _bounded_int(text: str) -> int:
    if len(text) > 17:
        raise RaftProtocolError("integer out of range")
    return int(text)


def _unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise RaftProtocolError("duplicate object key")
    return value


_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_keys,
    parse_constant=_refuse_constant,
    parse_float=_refuse_float,
    parse_int=_bounded_int,
)


def dump_json(value: Any) -> bytes:
    """Canonical ASCII JSON: sorted keys, no spaces, no non-finite numbers."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    ).encode("ascii")


def load_json(raw: bytes) -> Any:
    """Parse JSON without floats, duplicate keys, huge integers or deep nesting."""
    try:
        return _DECODER.decode(raw.decode("ascii"))
    except RaftProtocolError:
        raise
    except (ValueError, RecursionError) as exc:
        raise RaftProtocolError("malformed JSON") from exc


# ---------------------------------------------------------------------------
# Field types
# ---------------------------------------------------------------------------

def _natural(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= MAX_INTEGER:
        raise RaftProtocolError("expected an integer between 0 and 2**53-1")
    return value


def _positive(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= MAX_INTEGER:
        raise RaftProtocolError("expected an integer between 1 and 2**53-1")
    return value


def _flag(value: Any) -> bool:
    if type(value) is not bool:
        raise RaftProtocolError("expected a boolean")
    return value


def valid_text(value: Any) -> str:
    """Identifier supplied by a caller: non-empty, bounded, valid Unicode."""
    if type(value) is not str or not 1 <= len(value) <= MAX_TEXT_CHARS:
        raise RaftProtocolError(f"expected a string of 1 to {MAX_TEXT_CHARS} characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RaftProtocolError("string contains a lone surrogate") from exc
    return value


def valid_cluster_id(value: Any) -> str:
    if type(value) is not str or not _CLUSTER_ID.fullmatch(value):
        raise RaftProtocolError(
            "cluster id must be 1 to 64 lowercase letters, digits, dots or hyphens"
        )
    return value


def valid_store_id(value: Any) -> str:
    if type(value) is not str or not _STORE_ID.fullmatch(value):
        raise RaftProtocolError("store id must be 32 lowercase hexadecimal digits")
    return value


def validated_amount(value: Any, *, allow_zero: bool = False) -> Decimal | None:
    """Return a finite, bounded Decimal or None; reject bool and malformed input."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero):
        return None
    parts = amount.as_tuple()
    # Keep replicated arithmetic bounded; tiny scientific-notation values can
    # otherwise force extreme Decimal precision despite being below MAX_AMOUNT.
    if len(parts.digits) > 128 or abs(parts.exponent) > 128:
        return None
    if amount > MAX_AMOUNT:
        return None
    return amount


def _amount(value: Any, *, allow_zero: bool) -> str:
    """Decimal amount as its one canonical string."""
    if type(value) is not str or len(value) > 300:
        raise RaftProtocolError("expected an amount encoded as a decimal string")
    amount = validated_amount(value, allow_zero=allow_zero)
    if amount is None or str(amount) != value:
        raise RaftProtocolError("amount is not a canonical bounded decimal")
    return value


def _positive_amount(value: Any) -> str:
    return _amount(value, allow_zero=False)


def _non_negative_amount(value: Any) -> str:
    return _amount(value, allow_zero=True)


def _checked_fields(
    value: Any, fields: Mapping[str, Callable[[Any], Any]], what: str,
) -> dict[str, Any]:
    """Validate an object against an exact key set, field by field."""
    if type(value) is not dict or value.keys() != fields.keys():
        raise RaftProtocolError(f"{what}: unexpected or missing fields")
    checked = {}
    for name, check in fields.items():
        try:
            checked[name] = check(value[name])
        except RaftProtocolError as exc:
            raise RaftProtocolError(f"{what}.{name}: {exc}") from exc
    return checked


# ---------------------------------------------------------------------------
# Replicated commands
# ---------------------------------------------------------------------------

# The closed set of operations a log entry may carry. Adding one is a protocol
# change: a member that does not know it refuses the entry instead of guessing.
COMMAND_FIELDS: dict[str, dict[str, Callable[[Any], str]]] = {
    "register_resource": {"resource_id": valid_text, "capacity": _non_negative_amount},
    "reserve": {
        "key": valid_text, "amount": _positive_amount,
        "resource_id": valid_text, "reservation_id": valid_text,
    },
    "commit": {"reservation_id": valid_text},
    "refund": {"reservation_id": valid_text},
    "release": {"reservation_id": valid_text},
    "reconcile_commit": {"reservation_id": valid_text},
    "reconcile_release": {"reservation_id": valid_text},
    "read_barrier": {},
}


def encode_command(op: str, args: Mapping[str, Any]) -> bytes:
    """Return the only valid log payload for one operation, or refuse it."""
    fields = COMMAND_FIELDS.get(op)
    if fields is None:
        raise RaftProtocolError("unknown replicated operation")
    checked = _checked_fields(dict(args), fields, op)
    payload = _COMMAND_PREFIX + dump_json({"v": COMMAND_VERSION, "op": op, "args": checked})
    if len(payload) > MAX_COMMAND_BYTES:
        raise RaftProtocolError("replicated command is too large")
    return payload


def decode_command(payload: bytes) -> Command:
    """Validate one command payload, including that its encoding is canonical."""
    if type(payload) is not bytes or not payload.startswith(_COMMAND_PREFIX):
        raise RaftProtocolError("not a replicated command")
    if len(payload) > MAX_COMMAND_BYTES:
        raise RaftProtocolError("replicated command is too large")
    value = load_json(payload[1:])
    if type(value) is not dict or value.keys() != {"v", "op", "args"}:
        raise RaftProtocolError("command: unexpected or missing fields")
    if type(value["v"]) is not int or value["v"] != COMMAND_VERSION:
        raise RaftProtocolError("command: unsupported command version")
    if type(value["op"]) is not str or value["op"] not in COMMAND_FIELDS:
        raise RaftProtocolError("command: unknown replicated operation")
    command = Command(
        value["op"], _checked_fields(value["args"], COMMAND_FIELDS[value["op"]], value["op"]),
    )
    if encode_command(command.op, command.args) != payload:
        raise RaftProtocolError("command: encoding is not canonical")
    return command


def validated_payload(payload: Any) -> bytes:
    """Accept exactly the two kinds of log payload: the no-op and a command."""
    if payload != NOOP_PAYLOAD:
        decode_command(payload)
    return payload


def _payload_to_json(payload: bytes) -> str | None:
    return None if payload == NOOP_PAYLOAD else payload[1:].decode("ascii")


def _payload_from_json(value: Any) -> bytes:
    if value is None:
        return NOOP_PAYLOAD
    if type(value) is not str or not value.isascii():
        raise RaftProtocolError("command must be an ASCII string")
    return validated_payload(_COMMAND_PREFIX + value.encode("ascii"))


def entry_to_json(entry: LogEntry) -> list:
    return [entry.index, entry.term, _payload_to_json(entry.payload)]


def entry_from_json(value: Any) -> LogEntry:
    if type(value) is not list or len(value) != 3:
        raise RaftProtocolError("log entry must be [index, term, command]")
    return LogEntry(_positive(value[0]), _natural(value[1]), _payload_from_json(value[2]))


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def _entries(value: Any) -> list[LogEntry]:
    if type(value) is not list or len(value) > MAX_ENTRIES_PER_FRAME:
        raise RaftProtocolError("too many log entries in one frame")
    return [entry_from_json(item) for item in value]


def _command_payload(value: Any) -> bytes:
    payload = _payload_from_json(value)
    if payload == NOOP_PAYLOAD:
        raise RaftProtocolError("a no-op cannot be submitted")
    return payload


def _chunk(value: Any) -> bytes:
    if type(value) is not str or len(value) > 4 * ((MAX_SNAPSHOT_CHUNK_BYTES + 2) // 3):
        raise RaftProtocolError("snapshot chunk is too large")
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RaftProtocolError("snapshot chunk is not base64") from exc
    if len(data) > MAX_SNAPSHOT_CHUNK_BYTES:
        raise RaftProtocolError("snapshot chunk is too large")
    return data


def _snapshot_size(value: Any) -> int:
    if _positive(value) > MAX_SNAPSHOT_BYTES:
        raise RaftProtocolError("snapshot is too large")
    return value


def _error_code(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 7:
        raise RaftProtocolError("unknown refusal code")
    return value


def _command_versions(value: Any) -> list[int]:
    if type(value) is not list or not 1 <= len(value) <= 16:
        raise RaftProtocolError("expected 1 to 16 command versions")
    return [_positive(item) for item in value]


# Exact fields of every frame. A frame type that is not listed does not exist:
# there is no administrative, membership or code-version message.
FRAME_FIELDS: dict[str, dict[str, Callable[[Any], Any]]] = {
    "hello": {
        "cluster": valid_cluster_id, "node": valid_text, "peer": valid_text,
        "store": valid_store_id, "commands": _command_versions,
    },
    "ping": {},
    "vote_request": {"term": _positive, "last_index": _positive, "last_term": _natural},
    "vote_grant": {"term": _positive},
    "append": {
        "term": _positive, "commit": _positive,
        "prev_index": _positive, "prev_term": _natural, "entries": _entries,
    },
    "append_reply": {"term": _positive, "next": _positive, "accepted": _flag},
    "snapshot": {
        "term": _positive, "index": _positive, "index_term": _natural, "size": _snapshot_size,
        "data": _chunk, "first": _flag, "last": _flag,
    },
    "snapshot_wait": {"term": _positive},
    "submit": {"request": _positive, "command": _command_payload},
    "submit_accepted": {"request": _positive, "index": _positive, "term": _positive},
    "submit_refused": {"request": _positive, "code": _error_code},
}

_FRAME_ENCODERS: dict[str, Callable[[Any], Any]] = {
    "entries": lambda entries: [entry_to_json(entry) for entry in entries],
    "command": _payload_to_json,
    "data": lambda data: base64.b64encode(data).decode("ascii"),
}


def encode_frame(kind: str, **fields: Any) -> bytes:
    """Encode one frame body. Our own frames obey the same schema as a peer's."""
    if kind not in FRAME_FIELDS:
        raise RaftProtocolError(f"unknown frame type {kind!r}")
    body = {
        name: _FRAME_ENCODERS[name](value) if name in _FRAME_ENCODERS else value
        for name, value in fields.items()
    }
    _checked_fields(body, FRAME_FIELDS[kind], kind)
    raw = dump_json({"type": kind, **body})
    if len(raw) > MAX_FRAME_BYTES:
        raise RaftProtocolError("frame is too large")
    return raw


def decode_frame(raw: bytes) -> tuple[str, dict[str, Any]]:
    """Decode and validate one frame body received from a peer."""
    if len(raw) > MAX_FRAME_BYTES:
        raise RaftProtocolError("frame is too large")
    value = load_json(raw)
    if type(value) is not dict or type(value.get("type")) is not str:
        raise RaftProtocolError("frame must be an object with a type")
    kind = value.pop("type")
    if kind not in FRAME_FIELDS:
        raise RaftProtocolError("unknown frame type")
    return kind, _checked_fields(value, FRAME_FIELDS[kind], kind)
