"""The Raft formats are closed: whatever does not match its schema is refused.

These tests need no Raft engine and no cryptography package.
"""
import ast
import json
import pickle
import random
from pathlib import Path

import pytest

from tenir_governance.operations import raft_codec as codec
from tenir_governance.operations.raft_codec import (
    LogEntry, RaftProtocolError, decode_command, decode_frame, encode_command, encode_frame,
)

STORE = "0123456789abcdef" * 2
RESERVE = {"key": "k", "amount": "10", "resource_id": "r", "reservation_id": "id-1"}
COMMAND = encode_command("reserve", RESERVE)
FRAMES = {
    "hello": {"cluster": "c1", "node": "10.0.0.1:7", "peer": "10.0.0.2:7", "store": STORE, "commands": [1]},
    "ping": {},
    "vote_request": {"term": 3, "last_index": 9, "last_term": 2},
    "vote_grant": {"term": 3},
    "append": {
        "term": 3, "commit": 8, "prev_index": 8, "prev_term": 2,
        "entries": [LogEntry(9, 3, codec.NOOP_PAYLOAD), LogEntry(10, 3, COMMAND)],
    },
    "append_reply": {"term": 3, "next": 11, "accepted": True},
    "snapshot": {
        "term": 3, "index": 7, "index_term": 2, "size": 4, "data": b"\x00\xff{}",
        "first": True, "last": True,
    },
    "snapshot_wait": {"term": 3},
    "submit": {"request": 5, "command": COMMAND},
    "submit_accepted": {"request": 5, "index": 12, "term": 3},
    "submit_refused": {"request": 5, "code": 2},
}


def _frame(kind, **changes):
    """A frame as a hostile peer could write it: valid JSON, any content."""
    body = json.loads(encode_frame(kind, **FRAMES[kind]))
    for name, value in changes.items():
        if value is KeyError:
            del body[name]
        else:
            body[name] = value
    return json.dumps(body).encode()


def test_every_frame_type_survives_a_round_trip():
    assert FRAMES.keys() == codec.FRAME_FIELDS.keys()
    for kind, fields in FRAMES.items():
        assert decode_frame(encode_frame(kind, **fields)) == (kind, fields)


@pytest.mark.parametrize("raw", [
    b"", b"\x00", b"[]", b"null", b'"ping"', b"{}", b'{"type":1}', b'{"type":["ping"]}',
    b'{"type":"ping"', b'{"type":"ping"}{"type":"ping"}', b'\xff\xfe{"type":"ping"}',
    b'{"type":"ping","type":"ping"}',
    b'{"type":"ping","more":1}',
    b'{"term":1.0,"type":"vote_grant"}', b'{"term":1e0,"type":"vote_grant"}',
    b'{"term":NaN,"type":"vote_grant"}', b'{"term":Infinity,"type":"vote_grant"}',
    b'{"term":123456789012345678901234567890,"type":"vote_grant"}',
    b"[" * 100_000,
    b'{"a":' * 50_000,
    pickle.dumps({"type": "ping"}),
    b" " * (codec.MAX_FRAME_BYTES + 1),
])
def test_malformed_frames_are_refused(raw):
    with pytest.raises(RaftProtocolError):
        decode_frame(raw)


@pytest.mark.parametrize("kind", [
    "timeout_now", "request_vote", "append_entries", "next_node_idx", "apply_command",
    "status", "add", "remove", "set_version", "transfer", "eval", "",
])
def test_there_is_no_administrative_or_engine_message(kind):
    with pytest.raises(RaftProtocolError, match="unknown frame type"):
        decode_frame(json.dumps({"type": kind, "term": 1}).encode())


@pytest.mark.parametrize("kind,changes", [
    ("vote_grant", {"term": 0}), ("vote_grant", {"term": -1}), ("vote_grant", {"term": True}),
    ("vote_grant", {"term": "3"}), ("vote_grant", {"term": None}), ("vote_grant", {"term": 2 ** 53}),
    ("vote_grant", {"term": KeyError}),
    ("append_reply", {"accepted": 1}), ("append_reply", {"next": 0}),
    ("hello", {"store": STORE.upper()}), ("hello", {"store": "../../etc/passwd"}),
    ("hello", {"cluster": "C1"}), ("hello", {"cluster": ""}), ("hello", {"cluster": "a" * 65}),
    ("hello", {"cluster": "c1\n"}), ("hello", {"node": ""}), ("hello", {"node": "n" * 1025}),
    ("hello", {"node": "\ud800"}), ("hello", {"commands": []}), ("hello", {"commands": [1] * 17}),
    ("hello", {"commands": [True]}), ("hello", {"commands": 1}),
    ("append", {"entries": {}}), ("append", {"entries": [[9, 3]]}),
    ("append", {"entries": [[9, 3, None, None]]}), ("append", {"entries": [[0, 3, None]]}),
    ("append", {"entries": [[9, 3, "not a command"]]}), ("append", {"entries": [[9, 3, ""]]}),
    ("append", {"entries": [[9, 3, None]] * (codec.MAX_ENTRIES_PER_FRAME + 1)}),
    ("snapshot", {"data": "!!!!"}), ("snapshot", {"data": "AAA"}), ("snapshot", {"data": None}),
    ("snapshot", {"data": "A" * (4 * codec.MAX_SNAPSHOT_CHUNK_BYTES)}),
    ("snapshot", {"size": codec.MAX_SNAPSHOT_BYTES + 1}), ("snapshot", {"size": 0}),
    ("submit", {"command": None}), ("submit", {"command": 5}), ("submit", {"command": "{}"}),
    ("submit_refused", {"code": 0}), ("submit_refused", {"code": 8}),
])
def test_wrong_fields_are_refused(kind, changes):
    with pytest.raises(RaftProtocolError):
        decode_frame(_frame(kind, **changes))


def test_a_damaged_frame_never_raises_anything_else():
    """Whatever arrives, the answer is a valid frame or one known exception."""
    rng = random.Random(20)
    originals = [encode_frame(kind, **fields) for kind, fields in FRAMES.items()]
    refused = 0
    for _ in range(20_000):
        raw = bytearray(rng.choice(originals))
        for _ in range(rng.randint(1, 3)):
            position = rng.randrange(len(raw))
            action = rng.randrange(3)
            if action == 0:
                raw[position] = rng.randrange(256)
            elif action == 1:
                del raw[position:position + rng.randint(1, 8)]
            else:
                raw[position:position] = rng.choice((b'"', b"{", b"[", b"\\u0000", b"9" * 20, b"\xff"))
            if not raw:
                break
        try:
            kind, fields = decode_frame(bytes(raw))
        except RaftProtocolError:
            refused += 1
        else:
            assert decode_frame(encode_frame(kind, **fields)) == (kind, fields)
    assert refused > 15_000


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def test_a_command_has_exactly_one_encoding():
    assert decode_command(COMMAND) == ("reserve", RESERVE)
    text = COMMAND[1:].decode()
    for other in (
        text.replace(",", ", "),
        text.replace('"k"', '"\\u006b"'),
        json.dumps({"v": 1, "op": "reserve", "args": RESERVE}, separators=(",", ":")),
        " " + text, text + "\n",
    ):
        assert json.loads(other) == json.loads(text)
        with pytest.raises(RaftProtocolError):
            decode_command(b"\x00" + other.encode())


@pytest.mark.parametrize("amount", [
    "0", "-1", "+1", "01", "1.", ".5", " 1", "1_000", "1e2", "NaN", "Infinity", "sNaN", "", "٣",
    "1000000000000000001", "1E-129", "0." + "1" * 129, "9" * 400, 10, 10.0, True, None,
])
def test_amounts_that_are_not_canonical_and_bounded_are_refused(amount):
    with pytest.raises(RaftProtocolError):
        encode_command("reserve", {**RESERVE, "amount": amount})


@pytest.mark.parametrize("op,args", [
    ("reserve", {}), ("reserve", {**RESERVE, "timestamp": "1"}), ("read_barrier", {"x": "1"}),
    ("reserve", {**RESERVE, "key": ""}), ("reserve", {**RESERVE, "key": 5}),
    ("reserve", {**RESERVE, "key": "k" * 1025}), ("reserve", {**RESERVE, "key": "\udfff"}),
    ("__class__", {}), ("destroy", {}), ("replace_state", {"state": "x"}), (None, {}),
    # 1024 characters each, but more than 16 KiB once escaped
    ("reserve", {**RESERVE, "key": "\U0001f600" * 1024, "resource_id": "\U0001f600" * 1024}),
])
def test_unknown_operations_and_arguments_are_refused(op, args):
    with pytest.raises(RaftProtocolError):
        encode_command(op, args)


def test_other_command_versions_are_refused():
    payload = b"\x00" + codec.dump_json({"v": 2, "op": "read_barrier", "args": {}})
    with pytest.raises(RaftProtocolError, match="version"):
        decode_command(payload)


def test_a_pickled_command_is_refused_and_not_executed(tmp_path):
    witness = tmp_path / "executed"

    class Exploit:
        def __reduce__(self):
            return Path.touch, (witness,)

    raw = pickle.dumps(Exploit())
    pickle.loads(raw)
    assert witness.exists(), "the exploit itself must work for this test to mean anything"
    witness.unlink()
    for payload in (raw, b"\x00" + raw, b"\x01" + raw):
        with pytest.raises(RaftProtocolError):
            codec.validated_payload(payload)
        with pytest.raises(RaftProtocolError):
            decode_frame(payload)
    assert not witness.exists()


def test_no_raft_module_deserializes_python_objects():
    """Tripwire for a regression: no module of the backend may import these."""
    forbidden = {"pickle", "_pickle", "cPickle", "marshal", "shelve", "dill", "cloudpickle", "yaml"}
    folder = Path(codec.__file__).parent
    modules = sorted(folder.glob("raft_*.py"))
    assert len(modules) == 6
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                {alias.name for alias in node.names} if isinstance(node, ast.Import)
                else {node.module} if isinstance(node, ast.ImportFrom) else set()
            )
            assert not {str(name).partition(".")[0] for name in names} & forbidden, path.name
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in ("eval", "__import__"), path.name
