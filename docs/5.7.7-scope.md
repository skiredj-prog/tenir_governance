# What 5.7.7 excludes

Status: 5.7.7 was published on PyPI on 2026-12-16 (tag `v5.7.7`, commit
`a959dc3`). This declaration was written for the candidate and applies
unchanged to the published release: none of the three exclusions below was
lifted before publication.

This declaration applies to the default in-process governor, first on the local
candidate derived from `0b2e7e35d2f8601578da19ba5fe04d141d2404ff`, and now on the
published 5.7.7. A deployment that needs any guarantee below cannot rely on
5.7.7 alone. The
three exclusions limit what the implementation claims. Each remains an
`IMPLEMENTATION_GAP` in the assessment. No harness row changes status, no
HOLD is lifted and no release or independent review is implied.

## CT-R4-004a · Valid authority at the time of effect

**Excluded from 5.7.7.** Default admissions have no individual authorization
deadline. The policy clock τ_K limits time spent on HOLD. Once admitted, an
operation can still dispatch after that interval if the mandate checks pass.
Choosing a universal lifetime or treating τ_K as one would change policy.

To claim this guarantee, persist the declared bound on the grant, define
the clock and enforce the bound where the effect becomes irreversible,
including retries and restarts. Test the boundary with a real effect observer
and show that an old grant cannot cause an effect after expiry. A later
grant must be distinguishable from the expired grant.

The local test `test_hold_timeout_does_not_expire_an_admission` advances the
governor clock and observes a mock provider. It demonstrates the absence of
that protection from τ_K. No grant in the test has an explicit expiry.

## CT-R4-007 · Signed receipt for every disposition

**Excluded from 5.7.7.** The default ledger links entries with unkeyed hashes.
An actor who can rewrite a complete copy can produce another internally
consistent history. The experimental Profile S commit evidence covers
specific authorization and consumption steps. It supplies no general
signing identity or independent verification path for every disposition.

To claim this guarantee, define a canonical receipt and trusted verification
keys, including rotation. Bind each outcome to its request, policy and time.
Verify every disposition independently, including refusals and HOLD. Reject
altered fields and untrusted keys, and define what happens if signing fails.

The local test `test_consistent_ledger_copy_cannot_authenticate_a_disposition`
changes a disposition in a copy. Verification fails until the copy is
rehashed without any secret. A separately trusted anchor could expose
the substitution.

## CT-R3-002 · Bounded propagation of revocation

**Excluded from 5.7.7.** With mandate revalidation enabled, dispatch can refuse
an earlier reservation once removal of its registered actor is visible in
the local membrane. The runtime supplies neither a cross-instance propagation
mechanism nor an upper latency bound from the authoritative revocation.
An isolated worker can still dispatch. A local check cannot set a deployment
service level or establish refusal of every new request.

To claim this guarantee, declare the source, clock and maximum propagation
delay. Observe independent workers, caches, partitions and recovery. After
the bound, show refusal both for fresh requests and for commits under earlier
grants, including when freshness cannot be established.

The local test `test_revocation_is_local_to_the_membrane_that_observed_it`
compares two separate in-memory states with mock providers in one process.
It measures no network delay.

## Basis and review

The vector identifiers follow [runtime PR 146](https://github.com/skiredj-prog/tenir_governance/pull/146)
and the [pinned REG port](https://github.com/skiredj-prog/reg-conformance/blob/18c5679f96132b5d3e944632d665f1ae3bf36975/harness/ports/tenir_gov_576.py).
The [later port](https://github.com/skiredj-prog/reg-conformance/blob/80c2963f777edf80da7f892a135238811c89f94b/harness/ports/tenir_gov_576.py#L125-L143)
retains the same declarations. The correspondence with dossier M07 was
checked by AI review on 11 December 2026 against section C of its annex
`ANNEXE-ECARTS-RESIDUELS.md`, sha256
`bceab4ca0492bf68d4bb68508673663f2b56772a83e0d723b7e04b59121c4789`.
Rows C1 (`CT-R4-004a`), C2 (`CT-R4-007`) and C3 (`CT-R3-002`) record the
three vectors as `IMPLEMENTATION_GAP` under gate G7, which asks either to
fix them or to declare them outside 5.7.7 by a dated decision.
The tests characterize limits. If a guarantee is implemented, replace its
characterization with a refusal test and revisit the declaration and port.
Prepared and reviewed by OpenAI Codex (AI). Human review is pending.
