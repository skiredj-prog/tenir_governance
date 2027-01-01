# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
# This module is an extension on top of KB3 and TENIR 2.0 schema 1.2.
# It is NOT canonical, NOT doctrinal. It carries implementation-level
# governance enforcement authority only.
"""Signed decision receipts (RFC-4 §3, 5.8 development line).

A receipt says what the runtime decided about one operation, and anyone who
holds the public keys can check it without access to the runtime:

    python -m tenir_governance.receipts receipt.json keys.json

Every receipt is signed with Ed25519, and with ML-DSA-65 (FIPS 204) as well
when the deployment gives such a key. The signed body names every signer, so a
receipt from which one signature was removed no longer verifies.

A receipt proves that the holder of the key issued this decision. It does not
prove that the measures were true, nor that the effect took place. The time is
the runtime's own clock, not a trusted timestamp.

A journal seal (``controls.journal.seal_journal``) is signed with the same keys
and covers the exact bytes of an exported journal: whoever can rewrite a journal
can hash its ledger chain again, but cannot sign it:

    python -m tenir_governance.receipts seal.json keys.json --journal journal.json
"""
from __future__ import annotations

import base64
import binascii
import json
import sys
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Iterable, Mapping

RECEIPT_FORMAT = "tenir-gov/decision-receipt/1"
ED25519 = "ed25519"
ML_DSA_65 = "ml-dsa-65"

# RFC-4 §3.2.
RECEIPT_TYPES = {
    "PASS": "GRANT", "FLAG": "CONDITIONAL", "HOLD": "SUSPENSION", "HARD_VETO": "REFUSAL",
}
_BODY_FIELDS = frozenset({
    # RFC-4 §3.3
    "evaluation_id", "action_id", "disposition", "reason_codes", "timestamp",
    "policy_version", "threshold_version", "reproducibility_class",
    # what the decision is bound to
    "format", "receipt_type", "stage", "runtime_version", "policy_sha256", "rationale",
    "passage_id", "agent_id", "action_type", "operation_id", "resource_id", "amount", "payload_sha256",
    # terms: FLAG conditions, end of the admission, HOLD causes and deadline
    "flag_conditions", "admission_expires_at", "hold",
    "previous_receipt_sha256", "signers",
})
_DOMAIN = b"TENIR-GOV DECISION RECEIPT 1\x00"

SEAL_FORMAT = "tenir-gov/journal-seal/1"
_SEAL_FIELDS = frozenset({"format", "journal_sha256", "timestamp", "runtime_version", "signers"})
# Another domain: a seal never verifies as a receipt, nor a receipt as a seal.
_SEAL_DOMAIN = b"TENIR-GOV JOURNAL SEAL 1\x00"


class ReceiptError(ValueError):
    """A receipt, a key or a signer that cannot be used."""


def _check_json(value: Any, path: str = "body") -> None:
    if value is None or isinstance(value, (str, bool)) or type(value) is int:
        return
    if isinstance(value, list):
        for n, item in enumerate(value):
            _check_json(item, f"{path}[{n}]")
        return
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for key, item in value.items():
            _check_json(item, f"{path}.{key}")
        return
    # No floats: two languages may write the same one differently.
    raise ReceiptError(f"{path} is not a string, an integer, a boolean, null, a list or an object")


def _message(body: Mapping[str, Any], domain: bytes = _DOMAIN) -> bytes:
    _check_json(dict(body))
    try:
        return domain + json.dumps(
            dict(body), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ReceiptError("the receipt body is not valid Unicode text") from exc


def receipt_sha256(receipt: Mapping[str, Any]) -> str:
    """Digest of the signed body, by which the next receipt of the operation names this one."""
    return sha256(_message(receipt["body"])).hexdigest()


def _algorithm_of(private_key: Any) -> str:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:  # pragma: no cover - depends on the extra
        raise RuntimeError("Signed receipts need the 'receipts' extra: pip install 'tenir-governance[receipts]'") from exc
    if isinstance(private_key, Ed25519PrivateKey):
        return ED25519
    try:
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
    except ImportError:
        MLDSA65PrivateKey = ()
    if isinstance(private_key, MLDSA65PrivateKey):
        return ML_DSA_65
    raise ReceiptError("a receipt key is an Ed25519PrivateKey or an MLDSA65PrivateKey")


class ReceiptSigner:
    """Signs receipts with one Ed25519 key and, optionally, one ML-DSA-65 key.

    ``keys`` maps a key identifier to a ``cryptography`` private key. The
    runtime generates no key and stores none: where they live is the
    deployment's decision.
    """

    def __init__(self, keys: Mapping[str, Any]):
        self._keys: list[tuple[str, str, Any]] = []
        for key_id, private_key in keys.items():
            if not isinstance(key_id, str) or not key_id.strip():
                raise ReceiptError("a receipt key identifier is a non-empty string")
            self._keys.append((_algorithm_of(private_key), key_id, private_key))
        self._keys.sort(key=lambda k: (k[0], k[1]))
        algorithms = [alg for alg, _, _ in self._keys]
        if ED25519 not in algorithms or len(set(algorithms)) != len(algorithms):
            raise ReceiptError("receipts need exactly one Ed25519 key, and at most one ML-DSA-65 key")

    @property
    def signers(self) -> list[dict[str, str]]:
        return [{"alg": alg, "key_id": key_id} for alg, key_id, _ in self._keys]

    def public_keys(self) -> dict[str, dict[str, str]]:
        """What a verifier needs, as JSON: ``{key_id: {"alg", "public_key"}}`` (hex)."""
        return {key_id: {"alg": alg, "public_key": key.public_key().public_bytes_raw().hex()}
                for alg, key_id, key in self._keys}

    def _sign(self, body: Mapping[str, Any], domain: bytes) -> dict[str, Any]:
        body = {**body, "signers": self.signers}
        message = _message(body, domain)
        return {"body": body, "signatures": [
            {"alg": alg, "key_id": key_id, "signature": base64.b64encode(key.sign(message)).decode("ascii")}
            for alg, key_id, key in self._keys]}

    def sign(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._sign(body, _DOMAIN)

    def seal(self, journal: bytes, *, timestamp: str, runtime_version: str) -> dict[str, Any]:
        """Sign the SHA-256 of the exact bytes of a journal (called by ``controls.journal.seal_journal``)."""
        return self._sign({"format": SEAL_FORMAT, "journal_sha256": sha256(journal).hexdigest(),
                           "timestamp": timestamp, "runtime_version": runtime_version}, _SEAL_DOMAIN)


@dataclass(frozen=True)
class ReceiptCheck:
    """``refusal`` is a stable code, empty when the receipt is valid."""

    valid: bool
    refusal: str = ""
    algorithms: tuple[str, ...] = ()


def _public_key(alg: str, raw: bytes) -> Any:
    if alg == ED25519:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        return Ed25519PublicKey.from_public_bytes(raw)
    if alg == ML_DSA_65:
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
        return MLDSA65PublicKey.from_public_bytes(raw)
    raise ReceiptError(f"unknown algorithm {alg!r}")


def _is_signed(document: Any, fields: frozenset[str], format_name: str) -> bool:
    """A body with exactly these fields, in this format, and a list of signatures."""
    return (isinstance(document, Mapping) and set(document) == {"body", "signatures"}
            and isinstance(document["body"], dict) and set(document["body"]) == fields
            and isinstance(document["signatures"], list) and document["body"]["format"] == format_name)


def _verify_signatures(document: Mapping[str, Any], domain: bytes, public_keys: Mapping[str, Mapping[str, str]],
                       require: Iterable[str]) -> ReceiptCheck:
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm

    body, signatures = document["body"], document["signatures"]
    try:
        message = _message(body, domain)
        announced = [(s["alg"], s["key_id"]) for s in body["signers"]]
        given = [(s["alg"], s["key_id"]) for s in signatures]
        if not announced or len(set(announced)) != len(announced) or announced != given:
            return ReceiptCheck(False, "SIGNATURE_MISSING")
        for item in signatures:
            trusted = public_keys.get(item["key_id"])
            if trusted is None or trusted["alg"] != item["alg"]:
                return ReceiptCheck(False, "KEY_NOT_TRUSTED")
            key = _public_key(item["alg"], bytes.fromhex(trusted["public_key"]))
            key.verify(base64.b64decode(item["signature"], validate=True), message)
    except InvalidSignature:
        return ReceiptCheck(False, "SIGNATURE_INVALID")
    except (ImportError, UnsupportedAlgorithm):
        return ReceiptCheck(False, "ALGORITHM_UNAVAILABLE")
    except (AttributeError, KeyError, TypeError, ValueError, binascii.Error, RecursionError):
        return ReceiptCheck(False, "MALFORMED")
    algorithms = tuple(alg for alg, _ in announced)
    if not set(require) <= set(algorithms):
        return ReceiptCheck(False, "ALGORITHM_REQUIRED", algorithms)
    return ReceiptCheck(True, "", algorithms)


def verify_receipt(
    receipt: Any, public_keys: Mapping[str, Mapping[str, str]], *, require: Iterable[str] = (ED25519,),
) -> ReceiptCheck:
    """Check a receipt against the keys the verifier trusts. Never raises on a malformed receipt.

    Every signature the body announces must be present and valid. ``require``
    names the algorithms the verifier insists on: without ``"ml-dsa-65"`` in
    it, a receipt signed with Ed25519 alone is accepted.
    """
    if not _is_signed(receipt, _BODY_FIELDS, RECEIPT_FORMAT):
        return ReceiptCheck(False, "MALFORMED")
    if RECEIPT_TYPES.get(str(receipt["body"]["disposition"])) != receipt["body"]["receipt_type"]:
        return ReceiptCheck(False, "MALFORMED")
    return _verify_signatures(receipt, _DOMAIN, public_keys, require)


def verify_journal_seal(
    seal: Any, journal: bytes, public_keys: Mapping[str, Mapping[str, str]], *, require: Iterable[str] = (ED25519,),
) -> ReceiptCheck:
    """Check a seal and that it covers exactly these bytes. Never raises on a malformed seal.

    ``JOURNAL_DIFFERS``: the signatures are valid, for another journal.
    """
    if not _is_signed(seal, _SEAL_FIELDS, SEAL_FORMAT):
        return ReceiptCheck(False, "MALFORMED")
    check = _verify_signatures(seal, _SEAL_DOMAIN, public_keys, require)
    if check.valid and seal["body"]["journal_sha256"] != sha256(journal).hexdigest():
        return ReceiptCheck(False, "JOURNAL_DIFFERS", check.algorithms)
    return check


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m tenir_governance.receipts",
                                     description="Check a signed decision receipt, or the seal of a journal.")
    parser.add_argument("receipt", help="JSON file of one receipt, or of one seal with --journal")
    parser.add_argument("keys", help='JSON file {key_id: {"alg": ..., "public_key": hex}}')
    parser.add_argument("--journal", help="check a seal against the exact bytes of this journal file")
    parser.add_argument("--require", action="append", choices=(ED25519, ML_DSA_65),
                        help="algorithm that must be present (repeatable; default: ed25519)")
    args = parser.parse_args(argv)
    journal = None
    try:
        with open(args.receipt, encoding="utf-8") as stream:
            receipt = json.load(stream)
        with open(args.keys, encoding="utf-8") as stream:
            keys = json.load(stream)
        if not isinstance(keys, dict):
            raise ValueError("the key file is not a JSON object")
        if args.journal is not None:
            with open(args.journal, "rb") as stream:
                journal = stream.read()
    except (OSError, ValueError) as exc:
        print(f"cannot read: {exc}", file=sys.stderr)
        return 2
    require = args.require or (ED25519,)
    check = (verify_receipt(receipt, keys, require=require) if journal is None
             else verify_journal_seal(receipt, journal, keys, require=require))
    if not check.valid:
        print(f"REFUSED {check.refusal}")
        return 1
    body = receipt["body"]
    if journal is not None:
        print(f"VALID JOURNAL SEAL sha256={body['journal_sha256']} at={body['timestamp']} "
              f"signatures={'+'.join(check.algorithms)}")
        return 0
    print(f"VALID {body['receipt_type']} {body['disposition']} action={body['action_id']} "
          f"at={body['timestamp']} signatures={'+'.join(check.algorithms)}")
    return 0


__all__ = ["ED25519", "ML_DSA_65", "RECEIPT_FORMAT", "RECEIPT_TYPES", "ReceiptCheck", "ReceiptError",
           "ReceiptSigner", "SEAL_FORMAT", "receipt_sha256", "verify_journal_seal", "verify_receipt"]

if __name__ == "__main__":
    raise SystemExit(main())
