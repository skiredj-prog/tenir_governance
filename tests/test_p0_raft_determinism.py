"""Portable source-level guards for replicated command determinism."""
import ast
from pathlib import Path


def test_replicated_commands_have_no_local_time_or_randomness():
    source_path = Path(__file__).parents[1] / "tenir_governance/operations/raft_backend.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    state_machine = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "_RaftStateMachine"
    )
    forbidden = {
        "time", "monotonic", "perf_counter", "now", "utcnow", "uuid4",
        "random", "randint", "choice", "urandom", "token_bytes",
    }
    for method in state_machine.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(
            isinstance(decorator, ast.Name) and decorator.id == "replicated"
            for decorator in method.decorator_list
        ):
            continue
        calls = {
            node.func.attr if isinstance(node.func, ast.Attribute)
            else node.func.id if isinstance(node.func, ast.Name) else ""
            for node in ast.walk(method) if isinstance(node, ast.Call)
        }
        assert not (calls & forbidden), (
            f"non-deterministic call(s) in replicated {method.name}: {sorted(calls & forbidden)}"
        )


def test_raft_backend_refuses_a_shared_secret_and_requires_per_member_credentials():
    """FM-20: a secret shared by every member identifies none of them. The
    constructor refuses peer_auth_key and requires credentials and a store.
    Checked on the source, so it runs without pysyncobj installed."""
    source_path = Path(__file__).parents[1] / "tenir_governance/operations/raft_backend.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    backend = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RaftConsensusBackend"
    )
    constructor = next(
        node for node in backend.body
        if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    )
    arguments = {argument.arg for argument in constructor.args.args + constructor.args.kwonlyargs}
    assert {"credentials", "store_dir"} <= arguments
    # peer_auth_key is still accepted by name only to refuse it with a reason.
    raised = [
        ast.unparse(node.exc) for node in ast.walk(constructor)
        if isinstance(node, ast.Raise) and node.exc is not None
    ]
    assert any("peer_auth_key is no longer accepted" in message for message in raised)
    assert any("credentials=RaftNodeCredentials" in message for message in raised)
    assert any("store_dir is required" in message for message in raised)
    assert "_validate_peer_auth_key" not in source, "the shared-secret validator is gone"
