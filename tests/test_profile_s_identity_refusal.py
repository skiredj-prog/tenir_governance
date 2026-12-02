"""R8, the entry refusal that had no test (candidate 5.7.7, not released).

The candidate converts four structurally malformed requests into
INVALID_ARGUMENT at the API boundary instead of a HARD_VETO decision: a
non-canonical payload, an invalid amount, a missing or malformed Profile S
payload digest, and — the fourth — an invalid Profile S *identity*
(`operation_id` or `institutional_scope` outside the commit-id pattern,
`governor.py:745`). Only the fourth had no test on 38c198b.

The guarantee under test is the distinction itself: nothing is registered,
reserved, held or vetoed, and the ledger keeps the refusal under kernel "api",
so no trace can be read as a governance HARD_VETO on the action.
"""
import pytest

from tenir_governance.composition import (
    DualKernelGovernor, InvalidArgumentError, ScoringKernelAdapter,
)
from tenir_governance.composition.decisions import Decision
from tenir_governance.composition.policy import CompositionPolicy
from tenir_governance.membrane import MembraneState, TransitionMembrane
from tenir_governance.objects import Agent, Passage, Resource
from tenir_governance.operations import MockProvider
from tenir_governance.operations.payload_binding import canonical_payload_hash
from tenir_kernel.kernel import TenirKernel

CONDITIONS = ("ops supervision",)
M = dict(irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
         option_space=0.9, authority=0.9, context_fit=0.9, evidence_quality=0.9)
PAYLOAD = {"action_type": "payment"}
DIGEST = canonical_payload_hash(PAYLOAD)


def _profile_s_governor():
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=100.0))
    state.register_agent(Agent(agent_id="alice", authority_score=0.9))
    gov = DualKernelGovernor(ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state),
                             policy=CompositionPolicy(flag_conditions=CONDITIONS),
                             provider=MockProvider())
    gov.require_commit_authorization = True
    return gov, state.resources["budget"]


def _refused(gov, **kw):
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    with pytest.raises(InvalidArgumentError) as exc:
        gov.adjudicate(p, **M, payload=PAYLOAD, payload_digest=DIGEST, **kw)
    return p, exc.value


@pytest.mark.parametrize("bad", [
    " op-1",                  # leading space
    "-op-1",                  # does not start alphanumeric
    "op/1",                   # character outside the pattern
    "op\n1",                  # newline
    "o" + "p" * 128,          # 129 characters, over the bound
    123,                      # not a string
])
def test_an_invalid_operation_id_is_refused_at_entry(bad):
    gov, budget = _profile_s_governor()
    p, err = _refused(gov, operation_id=bad, institutional_scope="scope-1")
    assert err.field == "operation_id/institutional_scope"
    assert err.code == "INVALID_ARGUMENT"
    # Nothing registered, nothing reserved, no decision.
    assert gov.registry.get(p.idempotency_key) is None
    assert budget.reserved == 0.0
    d = err.to_dict()
    assert d["operation_state"] == "not_registered"
    assert "composed_decision" not in d and Decision.HARD_VETO.value not in str(d)


@pytest.mark.parametrize("bad", ["", " scope", "scope|1", None, 4.2])
def test_an_invalid_institutional_scope_is_refused_at_entry(bad):
    gov, budget = _profile_s_governor()
    p, err = _refused(gov, operation_id="op-1", institutional_scope=bad)
    assert err.field == "operation_id/institutional_scope"
    assert gov.registry.get(p.idempotency_key) is None
    assert budget.reserved == 0.0


def test_the_refusal_is_in_the_ledger_under_api_not_as_a_decision():
    """The 5.7.6 behaviour returned HARD_VETO here. The candidate must leave a
    trace that cannot be read as a governance decision on the action."""
    gov, _budget = _profile_s_governor()
    before = gov.ledger.entry_count
    _refused(gov, operation_id="op/1", institutional_scope="scope-1")
    entries = gov.ledger.entries[before:]
    assert [e.kernel for e in entries] == ["api"], entries
    assert entries[0].decision == "INVALID_ARGUMENT"
    assert Decision.HARD_VETO.value not in entries[0].decision
    assert "not a governance decision" in entries[0].rationale


def test_valid_profile_s_identities_are_admitted_so_the_refusal_is_not_blanket():
    """The counter-case: the same request with identities inside the pattern is
    adjudicated normally. Without it, the tests above would also pass if the
    gate refused everything."""
    gov, _budget = _profile_s_governor()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    r = gov.adjudicate(p, **M, payload=PAYLOAD, payload_digest=DIGEST,
                       operation_id="op-1", institutional_scope="scope.1:a_b-c")
    assert r["composed_decision"] in (Decision.PASS.value, Decision.FLAG.value), r
    assert gov.registry.get(p.idempotency_key) is not None


def test_an_empty_operation_id_falls_back_and_is_not_refused():
    """Measured asymmetry of the same block, worth recording: `operation_id`
    is replaced by the idempotency key before the pattern is checked
    (`operation_id = operation_id or idem_key`), so an EMPTY string is not
    refused — it falls back, like an omitted one. `institutional_scope` has no
    such fallback and an empty string there IS refused. The gate is therefore
    not symmetric between the two identities."""
    gov, _budget = _profile_s_governor()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    r = gov.adjudicate(p, **M, payload=PAYLOAD, payload_digest=DIGEST,
                       operation_id="", institutional_scope="scope-1")
    assert r["composed_decision"] in (Decision.PASS.value, Decision.FLAG.value), r
    assert gov.registry.get(p.idempotency_key).operation_id == p.idempotency_key

    gov2, _b2 = _profile_s_governor()
    p2, err = _refused(gov2, operation_id="op-1", institutional_scope="")
    assert err.field == "operation_id/institutional_scope"
    assert gov2.registry.get(p2.idempotency_key) is None


def test_an_omitted_operation_id_falls_back_to_the_idempotency_key():
    """Declared behaviour of the same block: `operation_id` left out takes the
    idempotency key, so omission is not a refusal — only a malformed value is."""
    gov, _budget = _profile_s_governor()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    r = gov.adjudicate(p, **M, payload=PAYLOAD, payload_digest=DIGEST,
                       institutional_scope="scope-1")
    assert r["composed_decision"] in (Decision.PASS.value, Decision.FLAG.value), r
    record = gov.registry.get(p.idempotency_key)
    assert record is not None and record.operation_id == p.idempotency_key
