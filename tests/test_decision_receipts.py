"""P0.2: every disposition carries a receipt that anyone holding the public keys can check."""
import copy
import json
import subprocess
import sys
from datetime import timedelta

import pytest

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from tenir_governance import Agent, Resource
from tenir_governance.composition.governor import DualKernelGovernor
from tenir_governance.composition.policy import CompositionPolicy
from tenir_governance.operations.provider import ProviderOutcome
from tenir_governance.receipts import (
    ED25519, ML_DSA_65, ReceiptError, ReceiptSigner, receipt_sha256, verify_receipt,
)
from tenir_governance.sdk import DualKernelCompositionClient
from test_commit_proof import GOOD, INVOICE, Bank, Clock, admit, again, governor, passage, send

ED, PQ = Ed25519PrivateKey.generate(), MLDSA65PrivateKey.generate()
BOTH = ReceiptSigner({"ops": ED, "ops-pq": PQ})
KEYS = BOTH.public_keys()
RFC4 = {"evaluation_id", "action_id", "disposition", "reason_codes", "timestamp", "policy_version",
        "threshold_version", "reproducibility_class"}


def signed(bank=None, signer=BOTH, **kwargs):
    gov = governor(bank, **kwargs)
    gov.receipt_signer = signer
    return gov


def check(receipt, **kwargs):
    return verify_receipt(receipt, KEYS, **{"require": (ED25519, ML_DSA_65), **kwargs})


def receipt_of(measures=None, **kwargs):
    gov = signed()
    return gov.adjudicate(passage("k1"), **{**GOOD, **(measures or {})}, resource_id="budget", amount=10.0,
                          payload=INVOICE, **kwargs)["decision_receipt"]


@pytest.mark.parametrize("measures, kind, disposition, codes", [
    ({}, "CONDITIONAL", "FLAG", ["SCORING_FLAG"]),
    ({"authority": None}, "SUSPENSION", "HOLD", ["MISSING_MEASURE"]),
    ({"authority": .1}, "REFUSAL", "HARD_VETO", ["SCORING_HARD_VETO"]),
])
def test_each_disposition_has_its_receipt(measures, kind, disposition, codes):
    receipt = receipt_of(measures)
    body = receipt["body"]
    assert check(receipt).valid and check(receipt).algorithms == (ED25519, ML_DSA_65)
    assert (body["receipt_type"], body["disposition"], body["reason_codes"]) == (kind, disposition, codes)
    assert RFC4 <= set(body) and all(body[name] for name in RFC4)
    assert (body["amount"], body["operation_id"]) == ("10.0", "")
    if disposition == "HOLD":
        assert body["hold"]["deadline"] and body["hold"]["causes"][0]["required_evidence"] == ["authority"]
    if disposition == "FLAG":
        assert body["flag_conditions"] == ["reviewed"]


def test_a_pass_has_its_receipt():
    class Passes:
        def adjudicate(self, **_):
            return {"decision": "PASS", "rationale": "fine"}

        malformed_measures = out_of_domain = staticmethod(lambda _: [])
    gov = signed()
    gov.scoring = Passes()
    body = admit(gov, "k1")["decision_receipt"]["body"]
    assert (body["receipt_type"], body["reason_codes"]) == ("GRANT", ["ALL_CHECKS_PASSED"])
    assert body["threshold_version"] == "UNDECLARED"


def test_a_check_that_vetoes_is_named():
    assert "I8" in admit(signed(), "k1", amount=500.0)["decision_receipt"]["body"]["reason_codes"]


@pytest.mark.parametrize("change", [
    lambda b: b.update(amount="99.0"), lambda b: b.update(disposition="PASS", receipt_type="GRANT"),
    lambda b: b.update(timestamp="2027-01-01T00:00:00+00:00"), lambda b: b["reason_codes"].append("X"),
    lambda b: b["signers"].reverse(), lambda b: b["signers"].pop(),
])
def test_an_altered_receipt_is_refused(change):
    receipt = receipt_of()
    change(receipt["body"])
    assert not check(receipt).valid
    assert not verify_receipt(receipt, KEYS).valid


@pytest.mark.parametrize("index", [0, 1])
def test_each_signature_counts(index):
    receipt, other = receipt_of(), receipt_of()
    removed = copy.deepcopy(receipt)
    del removed["signatures"][index]
    assert verify_receipt(removed, KEYS).refusal == "SIGNATURE_MISSING"
    receipt["signatures"][index]["signature"] = other["signatures"][index]["signature"]
    assert verify_receipt(receipt, KEYS).refusal == "SIGNATURE_INVALID"


def test_a_key_the_verifier_does_not_trust_is_refused():
    receipt = receipt_of()
    stranger = ReceiptSigner({"ops": Ed25519PrivateKey.generate(), "ops-pq": PQ})
    assert verify_receipt(receipt, stranger.public_keys()).refusal == "SIGNATURE_INVALID"
    assert verify_receipt(receipt, {"ops": KEYS["ops"]}).refusal == "KEY_NOT_TRUSTED"
    swapped = {**KEYS, "ops-pq": {**KEYS["ops-pq"], "alg": ED25519}}
    assert verify_receipt(receipt, swapped).refusal == "KEY_NOT_TRUSTED"


def test_the_verifier_decides_whether_one_signature_is_enough():
    gov = signed(signer=ReceiptSigner({"ops": ED}))
    receipt = admit(gov, "k1")["decision_receipt"]
    assert verify_receipt(receipt, KEYS).valid
    assert check(receipt).refusal == "ALGORITHM_REQUIRED"


@pytest.mark.parametrize("junk", [
    None, [], {}, "x", {"body": 1, "signatures": []}, {"body": {}, "signatures": []},
    {"body": {}, "signatures": [], "note": "x"},
])
def test_what_is_not_a_receipt_is_refused_without_an_error(junk):
    assert verify_receipt(junk, KEYS).refusal == "MALFORMED"


@pytest.mark.parametrize("name, value", [
    ("signers", 3), ("signers", [1]), ("amount", 1.5), ("rationale", "\ud800"), ("disposition", []), ("signers", [])])
def test_a_malformed_body_is_refused_without_an_error(name, value):
    receipt = receipt_of()
    receipt["body"][name] = value
    assert not verify_receipt(receipt, KEYS).valid


@pytest.mark.parametrize("keys", [
    {}, {"pq": PQ}, {"a": ED, "b": Ed25519PrivateKey.generate()}, {"": ED}, {"x": b"secret"},
    {"p256": generate_private_key(SECP256R1())}])
def test_a_signer_needs_one_ed25519_key(keys):
    with pytest.raises(ReceiptError):
        ReceiptSigner(keys)


def test_a_signer_of_another_kind_is_refused():
    gov = governor()
    with pytest.raises(TypeError):
        DualKernelGovernor(gov.scoring, gov.membrane, receipt_signer=object())


# -- Kept with the operation, and required before the effect ------------------

def test_receipts_follow_the_operation_across_a_restart(tmp_path):
    store, bank = str(tmp_path / "operations.json"), Bank(answer=ProviderOutcome.CONFIRMED)
    gov = signed(bank, store=store)
    gov.adjudicate(passage("k1"), **{**GOOD, "authority": None}, payload=INVOICE)
    gov.resolve_hold("k1", passage=passage("k1"), **GOOD, payload=INVOICE)
    restarted = signed(bank, store=store)
    first, second = restarted.registry.get("k1").receipts
    assert check(first).valid and check(second).valid
    assert [r["body"]["stage"] for r in (first, second)] == ["ADJUDICATION", "READJUDICATION"]
    assert second["body"]["previous_receipt_sha256"] == receipt_sha256(first)
    assert send(restarted, "k1")["operation_state"] == "confirmed"


def test_a_signature_that_fails_changes_no_decision_and_sends_nothing(monkeypatch):
    bank = Bank(answer=ProviderOutcome.CONFIRMED)
    gov = signed(bank)
    with monkeypatch.context() as broken:
        broken.setattr(ReceiptSigner, "sign", lambda *_: (_ for _ in ()).throw(RuntimeError("no key store")))
        result = admit(gov, "k1")
        assert result["composed_decision"] == "FLAG" and result["decision_receipt"] is None
        assert "no key store" in result["receipt_error"]
        assert gov.issue_receipt("k1")["issued"] is False
    refused = send(gov, "k1")
    assert (refused["dispatched"], refused["receipt_refusal"]) == (False, "RECEIPT_MISSING")
    assert refused["operation_state"] == "reserved" and bank.effects == []
    issued = gov.issue_receipt("k1")
    assert issued["issued"] and issued["decision_receipt"]["body"]["stage"] == "ISSUED_AFTERWARDS"
    assert gov.issue_receipt("k1")["issued"] is False
    assert send(gov, "k1")["dispatched"] is True


@pytest.mark.parametrize("name, value", [
    ("amount", 90.0), ("payload_hash", "0" * 64), ("passage_id", "p9"), ("operation_id", "y"),
    ("flag_conditions", ["nothing"]), ("composed_decision", "PASS"), ("admission_expires_at", "2999-01-01T00:00:00+00:00")])
def test_a_record_that_left_its_receipt_is_not_sent(name, value):
    bank = Bank(answer=ProviderOutcome.CONFIRMED)
    gov = signed(bank)
    admit(gov, "k1")
    setattr(gov.registry.get("k1"), name, value)
    gov.registry._records["k1"].flag_conditions_met = {"nothing": "x"} if name == "flag_conditions" else None
    met = {"nothing": "x"} if name == "flag_conditions" else {"reviewed": "yes"}
    refused = gov.dispatch_and_execute("k1", metadata=INVOICE, flag_conditions_met=met)
    assert refused["dispatched"] is False and refused["receipt_refusal"].startswith("RECEIPT_DIFFERS")
    assert bank.effects == []


def test_the_receipt_of_a_hold_does_not_open_a_dispatch():
    gov = signed(Bank())
    gov.adjudicate(passage("k1"), **{**GOOD, "authority": None}, payload=INVOICE)
    signer, gov.receipt_signer = gov.receipt_signer, None
    gov.resolve_hold("k1", passage=passage("k1"), **GOOD, payload=INVOICE)
    gov.receipt_signer = signer
    assert send(gov, "k1")["receipt_refusal"] == "RECEIPT_DIFFERS (disposition, flag_conditions)"


def test_a_taken_key_gets_a_refusal_that_never_stands_for_the_first_operation():
    gov = signed()
    first = admit(gov, "k1")["decision_receipt"]
    body = admit(gov, "k1", amount=33.0)["decision_receipt"]["body"]
    assert (body["disposition"], body["reason_codes"], body["amount"]) == ("HARD_VETO", ["DUPLICATE_KEY"], "33.0")
    assert gov.registry.get("k1").receipts == [first]


@pytest.mark.parametrize("path", ["resolve", "expire"])
def test_an_expiry_has_its_receipt(path):
    clock = Clock()
    gov = signed(clock=clock)
    gov.adjudicate(passage("k1"), **{**GOOD, "authority": None}, resource_id="budget", amount=10.0, payload=INVOICE)
    clock.at = clock.at + timedelta(seconds=901)
    result = again(gov, "k1") if path == "resolve" else gov.expire_hold("k1")
    body = result["decision_receipt"]["body"]
    assert (body["disposition"], body["stage"], body["reason_codes"]) == ("HOLD", "EXPIRY", ["HOLD_EXPIRED"])


def test_a_withdrawn_mandate_has_its_receipt():
    gov = signed(Bank())
    admit(gov, "k1")
    del gov.membrane.state.agents["a"]
    body = send(gov, "k1")["decision_receipt"]["body"]
    assert (body["receipt_type"], body["reason_codes"]) == ("REFUSAL", ["MANDATE_REVALIDATION_FAILED"])


def test_the_policy_is_bound_by_its_content_not_only_its_name():
    first, second = signed(), signed(admission_validity_seconds=60)
    a, b = (admit(g, "k1")["decision_receipt"]["body"] for g in (first, second))
    assert a["policy_version"] == b["policy_version"] and a["policy_sha256"] != b["policy_sha256"]


def test_without_a_signer_nothing_changes():
    gov = governor(Bank(answer=ProviderOutcome.CONFIRMED))
    result = admit(gov, "k1")
    assert not {"decision_receipt", "receipt_error"} & set(result)
    assert gov.issue_receipt("k1")["issued"] is False
    assert send(gov, "k1")["dispatched"] is True


def test_the_client_takes_a_signer():
    client = DualKernelCompositionClient(receipt_signer=BOTH, policy=CompositionPolicy(
        flag_conditions=("reviewed",), hold_tau_k_seconds=900.0, hold_tau_k_source="test fixture"))
    client.register_agent(Agent(agent_id="a", authority_score=.9))
    client.register_resource(Resource(resource_id="budget", capacity=10.0))
    assert check(client.adjudicate(passage("k1"), **GOOD)["decision_receipt"]).valid


def test_the_command_checks_a_receipt_without_the_runtime(tmp_path):
    receipt, keys = tmp_path / "receipt.json", tmp_path / "keys.json"
    keys.write_text(json.dumps(KEYS), encoding="utf-8")

    def run(content, *options):
        receipt.write_text(content, encoding="utf-8")
        return subprocess.run([sys.executable, "-m", "tenir_governance.receipts", str(receipt), str(keys), *options],
                              capture_output=True, text=True)
    good = receipt_of()
    ok = run(json.dumps(good), "--require", "ed25519", "--require", "ml-dsa-65")
    assert ok.returncode == 0 and "VALID CONDITIONAL FLAG action=k1" in ok.stdout
    good["body"]["amount"] = "1.0"
    refused = run(json.dumps(good))
    assert refused.returncode == 1 and "SIGNATURE_INVALID" in refused.stdout
    assert run("not json").returncode == 2


def test_a_receipt_rewritten_in_the_store_with_its_record_opens_nothing():
    bank = Bank(answer=ProviderOutcome.CONFIRMED)
    gov = signed(bank)
    admit(gov, "k1")
    record = gov.registry.get("k1")
    record.amount = 9.0
    record.receipts[-1]["body"]["amount"] = "9.0"
    assert send(gov, "k1")["receipt_refusal"] == "SIGNATURE_INVALID"
    # An attacker who writes the store cannot fall back to one signature either.
    gov = signed(bank, signer=ReceiptSigner({"ops": ED}))
    admit(gov, "k1")
    gov.receipt_signer = BOTH
    assert send(gov, "k1")["receipt_refusal"] == "ALGORITHM_REQUIRED"
    assert bank.effects == []


def test_a_signed_body_still_has_to_make_sense():
    body = receipt_of()["body"]
    assert verify_receipt(BOTH.sign({**body, "receipt_type": "GRANT"}), KEYS).refusal == "MALFORMED"
    with pytest.raises(ReceiptError):
        BOTH.sign({**body, "amount": 1.5})


def test_a_missing_receipt_uses_up_no_yes_and_a_receipt_replaces_no_yes(tmp_path):
    from test_gate_guardrails import BAD, held, no, yes
    d, request = held(tmp_path)
    d.gov.receipt_signer = BOTH
    d.answer("k", yes(request, d.clock.now))
    assert d.send("k", BAD)["receipt_refusal"] == "RECEIPT_MISSING" and d.verifier.engaged == []
    assert d.gov.issue_receipt("k")["issued"]
    d.answer("k", no(request, d.clock.now))
    refused = d.send("k", BAD)
    assert refused["dispatched"] is False and d.provider.executed == [] and d.verifier.engaged == []
    now = refused["approval_requests"][0]
    d.answer("k", yes(now, d.clock.now, approval_id="APP-2", nonce="n-2"))
    assert d.send("k", BAD)["dispatched"] is True and d.provider.executed == ["k"]
