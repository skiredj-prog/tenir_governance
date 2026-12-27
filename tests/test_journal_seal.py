"""What binds a signed proof to the rules and to the journal: ``policy_sha256`` with a control gate, and the journal seal."""
import copy
import hashlib
import json
import subprocess
import sys
from dataclasses import asdict

import pytest

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from tenir_governance.controls import ControlGate, export_journal, journal_bytes, observe, seal_journal
from tenir_governance.receipts import (
    ED25519, ML_DSA_65, ReceiptError, ReceiptSigner, verify_journal_seal, verify_receipt,
)
from tests.test_control_gate import admit, gate, governor, send
from tests.test_gate_guardrails import enforce_05, gate_of

BOTH = ReceiptSigner({"ops": Ed25519PrivateKey.generate(), "ops-pq": MLDSA65PrivateKey.generate()})
KEYS = BOTH.public_keys()
EFFECT = {"idempotency_key": "k1", "provider_reference": "ref-1", "action_type": "payment", "agent_id": "agent",
          "amount": 100.0, "payload": {"invoice": "k1"}, "payload_hash": "x"}


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


def check(seal, journal, **kwargs):
    return verify_journal_seal(seal, journal_bytes(journal), KEYS, **{"require": (ED25519, ML_DSA_65), **kwargs})


@pytest.fixture
def paid():
    """One payment admitted and sent, its journal and the seal of that journal."""
    gov = governor()
    gov.receipt_signer = BOTH
    admit(gov, "k1")
    send(gov, "k1")
    journal = export_journal(gov, deployment="d1", synthetic=True, provider_effects=[EFFECT])
    return gov, journal, seal_journal(gov, journal)


# -- The rules a receipt covers ----------------------------------------------

def test_the_receipt_of_an_admission_names_the_controls_that_objected_to_nothing(tmp_path):
    one = gate(tmp_path, "flag_by_payload")
    gov = governor(one)
    gov.receipt_signer = BOTH
    body = admit(gov, "k1")["decision_receipt"]["body"]
    document = gov.policy_document()
    assert body["disposition"] == "FLAG" and body["policy_sha256"] == sha(document)
    [rule] = json.loads(document)["control_gate"]
    assert (rule["contract_sha256"], rule["code_sha256"]) == (one.contracts[0].contract_sha256, one.contracts[0].code_sha256)
    assert (rule["mode"], rule["act_id"]) == ("ENFORCE", "")  # enforce_unadmitted: a rule nobody admitted says so


def test_another_control_or_another_mode_is_another_policy(tmp_path):
    gates = [None, gate(tmp_path, "flag_by_payload"), gate(tmp_path, "flag_by_payload", mode="SHADOW"),
             gate(tmp_path, "flag_others")]
    assert len({governor(g).policy_document() for g in gates}) == len(gates)


def test_the_act_that_blocks_its_end_or_why_it_no_longer_blocks_are_in_the_rules(tmp_path):
    contract, act = enforce_05(tmp_path)
    [blocks] = gate_of((contract, act)).rules()
    assert (blocks["mode"], blocks["act_id"], blocks["demoted"]) == ("ENFORCE", act["act_id"], "")
    assert (blocks["act_effective_at"], blocks["act_ends"]) == (act["effective_at"], act["expires_at"])
    [withdrawn] = ControlGate([contract], admission_register={}).rules()
    assert (withdrawn["mode"], withdrawn["act_id"]) == ("SHADOW", "")
    assert withdrawn["demoted"] == f"act {act['act_id']} is not in the register of acts in force"


def test_an_act_rewritten_in_the_register_is_another_policy_even_for_a_control_that_only_observes(tmp_path):
    observed = gate(tmp_path, "flag_by_payload", mode="SHADOW").contracts
    register = {"ACT-1": "a" * 64}

    def named(**given):
        return json.loads(governor(ControlGate(observed, **given)).policy_document())["admission_register_sha256"]

    text = json.dumps({"act_ends": {}, "act_reviews": {}, "admission_register": register}, sort_keys=True, separators=(",", ":"))
    assert named(admission_register=register) == sha(text)
    others = [named(), named(admission_register={}), named(admission_register={"ACT-1": "b" * 64}),
              named(admission_register=register, act_ends={"ACT-1": "2027-03-24T00:00:00Z"}),
              named(admission_register=register, act_reviews={"ACT-1": "2027-02-22T00:00:00Z"})]
    assert others[0] == "" and len({sha(text), *others}) == 6


def test_without_a_gate_the_policy_digest_is_that_of_the_composition_policy(paid):
    gov, journal, _ = paid
    text = json.dumps(asdict(gov.policy), sort_keys=True, separators=(",", ":"), default=str)
    assert {r["body"]["policy_sha256"] for r in journal["operations"][0]["receipts"]} == {sha(text)}


# -- The seal of a journal ---------------------------------------------------

def test_the_bytes_to_keep_have_one_form():
    assert journal_bytes({"b": [1, 2.0, None], "a": "payé"}) == '{"a":"payé","b":[1,2.0,null]}'.encode("utf-8")
    with pytest.raises(ValueError):
        journal_bytes({"amount": float("nan")})


def test_a_seal_covers_the_bytes_an_observation_pass_names(paid):
    _, journal, seal = paid
    assert check(seal, journal).valid and check(seal, journal).algorithms == (ED25519, ML_DSA_65)
    assert seal["body"]["journal_sha256"] == sha(journal_bytes(journal)) == observe([], journal)["journal_sha256"]
    assert journal["source"]["signed"] is False  # the seal is a document of its own


@pytest.mark.parametrize("change", [
    lambda j: j["operations"][0].update(amount=1.0),
    lambda j: j["provider_effects"].clear(),
    lambda j: j["ledger"].pop(),
    lambda j: j["source"].update(synthetic=False),
])
def test_a_changed_journal_is_not_the_sealed_one(paid, change):
    _, journal, seal = paid
    altered = copy.deepcopy(journal)
    change(altered)
    assert check(seal, altered).refusal == "JOURNAL_DIFFERS"


def test_a_ledger_hashed_again_passes_its_own_chain_and_not_the_seal():
    gov = governor()
    gov.receipt_signer = BOTH
    admit(gov, "k1")
    seal = seal_journal(gov, export_journal(gov))
    gov.ledger.entries[0].rationale = "another reason"
    previous = "GENESIS"
    for entry in gov.ledger.entries:
        entry.previous_hash = previous
        entry.chain_hash = previous = gov.ledger._entry_hash(entry)
    forged = export_journal(gov)
    assert forged["source"]["ledger_chains_valid"] == {"deployment": True}
    assert check(seal, forged).refusal == "JOURNAL_DIFFERS"


def test_a_seal_needs_every_signature_from_a_trusted_key(paid):
    _, journal, seal = paid
    for index in (0, 1):
        removed = copy.deepcopy(seal)
        del removed["signatures"][index]
        assert check(removed, journal).refusal == "SIGNATURE_MISSING"
    later = copy.deepcopy(seal)
    later["body"]["timestamp"] = "2027-01-01T00:00:00+00:00"
    assert check(later, journal).refusal == "SIGNATURE_INVALID"
    assert verify_journal_seal(seal, journal_bytes(journal), {}).refusal == "KEY_NOT_TRUSTED"
    one = ReceiptSigner({"ops": Ed25519PrivateKey.generate()})
    alone = one.seal(journal_bytes(journal), timestamp="t", runtime_version="v")
    assert verify_journal_seal(alone, journal_bytes(journal), one.public_keys()).valid
    assert verify_journal_seal(
        alone, journal_bytes(journal), one.public_keys(), require=(ML_DSA_65,)).refusal == "ALGORITHM_REQUIRED"


def test_a_receipt_is_not_a_seal_and_a_seal_is_not_a_receipt(paid):
    _, journal, seal = paid
    receipt = journal["operations"][0]["receipts"][0]
    assert check(receipt, journal).refusal == "MALFORMED" and verify_receipt(seal, KEYS).refusal == "MALFORMED"
    # The same body signed as a receipt: another domain, so the signature does not carry over.
    assert check(BOTH.sign(seal["body"]), journal).refusal == "SIGNATURE_INVALID"


@pytest.mark.parametrize("junk", [None, [], {}, "x", {"body": 1, "signatures": []}, {"body": {}, "signatures": []}])
def test_what_is_not_a_seal_is_refused_without_an_error(junk):
    assert verify_journal_seal(junk, b"{}", KEYS).refusal == "MALFORMED"


def test_without_a_signer_a_journal_is_exported_and_not_sealed():
    gov = governor()
    with pytest.raises(ReceiptError):
        seal_journal(gov, export_journal(gov))


def test_the_command_checks_a_seal_without_the_runtime(paid, tmp_path):
    _, journal, seal = paid
    paths = {name: tmp_path / f"{name}.json" for name in ("seal", "keys", "journal")}
    paths["seal"].write_text(json.dumps(seal), encoding="utf-8")
    paths["keys"].write_text(json.dumps(KEYS), encoding="utf-8")

    def run(data):
        paths["journal"].write_bytes(data)
        return subprocess.run([sys.executable, "-m", "tenir_governance.receipts", str(paths["seal"]), str(paths["keys"]),
                               "--journal", str(paths["journal"]), "--require", "ml-dsa-65"], capture_output=True, text=True)
    ok = run(journal_bytes(journal))
    assert ok.returncode == 0 and "VALID JOURNAL SEAL sha256=" + seal["body"]["journal_sha256"] in ok.stdout
    refused = run(journal_bytes(journal) + b"\n")
    assert refused.returncode == 1 and "JOURNAL_DIFFERS" in refused.stdout
