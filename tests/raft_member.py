"""One Raft member as a process of its own, driven through its standard input.

Every input line is a request, every output line the answer to one of them:

    {"id": 1, "call": "reserve", "args": ["key-1", "5", "budget"]}
    {"id": 1, "value": {"status": "RESERVED", ...}}   or   {"id": 1, "error": "..."}

The member stops when its input ends. See raft_campaign.py, which starts such
members as processes or in containers and makes them fail.
"""
from __future__ import annotations

import argparse
import dataclasses
import importlib.metadata
import json
import os
import platform
import ssl
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from tenir_governance.operations import raft_backend
from tenir_governance.operations.raft_transport import RaftNodeCredentials


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--address", required=True)
    parser.add_argument("--peers", nargs="*", default=[])
    parser.add_argument("--store", required=True)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--credentials", required=True, help="directory with the PEM files")
    parser.add_argument("--between-hosts", action="store_true", help="for a campaign only")
    arguments = parser.parse_args()
    if arguments.between_hosts:
        # FM-20 is open: the backend refuses every address but loopback. This
        # test program goes around that guard, because a campaign between
        # hosts is one of the things without which FM-20 cannot be closed.
        raft_backend._enforce_raft_dev_loopback = lambda *_addresses: None

    def file(name):
        return os.path.join(arguments.credentials, name)

    backend = raft_backend.RaftConsensusBackend(
        arguments.address, arguments.peers, store_dir=arguments.store,
        credentials=RaftNodeCredentials(
            cluster_id=arguments.cluster, certificate_file=file("node.pem"),
            private_key_file=file("node.key"), trust_bundle_file=file("trust.pem"),
            revoked_certificates_file=file("revoked.txt"),
        ),
    )
    output = threading.Lock()

    def answer(**fields):
        with output:
            print(json.dumps(fields, default=str), flush=True)

    def serve(request):
        try:
            value = getattr(backend, request["call"])(*request["args"])
            answer(id=request["id"], value=dataclasses.asdict(value) if dataclasses.is_dataclass(value) else value)
        except Exception as exc:
            answer(id=request["id"], error=f"{type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(32) as pool:
        answer(id=0, value={
            "python": platform.python_version(), "openssl": ssl.OPENSSL_VERSION,
            **{name: importlib.metadata.version(name) for name in ("pysyncobj", "cryptography")},
        })
        for line in sys.stdin:
            pool.submit(serve, json.loads(line))
        backend.destroy()


if __name__ == "__main__":
    main()
