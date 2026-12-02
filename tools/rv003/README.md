# RV-003 D0BC mechanical verifier (draft)

`verify_rv003_d0bc.py` re-reads the sealed archive `RV003_DEV3_D0BC_20261118T020835Z.zip`
(RV-003 DEV3 B3, run of 2026-11-18 02:08-02:11Z, candidate `59f6ab09…`). It uses the
Python standard library only and works read-only on an extracted copy. It never imports or
executes the candidate, the producer's harness or the producer's recount.

| Check | Rule |
|---|---|
| archive | SHA-256 and size equal the sidecar `RV003_DEV3_D0BC_20261118T020835Z.zip.sha256.json` |
| manifest | 7000 entries, every hash matches, no file outside the manifest |
| resultats | every `result.json` is PASS with no `ok: false`; totals equal `test_coverage.json` and `RUN_FINISHED.json` |
| stores | `integrity_check` on every `after` receiver DB; effects = consumptions = COMMITTED ops; no effect without consumption; declared effects per sub-case = before/after delta |
| fuites_cles | no PEM private-key header in the archive |
| candidat | `CANDIDATE_SHA` is the one cited in `VERDICT.md` |
| chaine_causale (finding, not failure) | per object: revisions 1, 2, 3… and `prev_event_id` = event of the previous revision |

`--selftest` applies 5 mutations to copies; each must make the targeted check fail.

Exit codes and labels: 0 `INTEGRITY_VERIFIED`; 1 `INTEGRITY_CHECK_FAILED`; 2 `INTEGRITY_VERIFIED_WITH_TRACE_FINDING`.
No label qualifies causality: the report states `causalite.qualification = NON_QUALIFIEE`, and a trace
finding is an open causal gap (PMO decision, 2026-12-02).

**Result (local 2026-11-29 and GitHub run 46284538709, Python 3.13; relabelled 2026-12-02):** exit 2, label
`INTEGRITY_VERIFIED_WITH_TRACE_FINDING`; 7000/7000, 94 PASS over 21 tests,
96 `after` DBs with 42 effects / 42 consumptions, 94 sub-cases compared without gap,
no private key, 5/5 mutations refused. One trace finding: in `D0-T08-a`, object
`idem-t08a` revision 4 has `prev_event_id` = 2 where 3 is expected. It stays an open causal gap.

**Limits.**
- Written on 2026-11-29 by an AI assistant, after the run: it was not frozen before the run. The rule that
  a verifier is frozen before each campaign applies to future campaigns only, not retroactively.
- Not covered: Ed25519 signatures, correctness of the frozen oracles, key custody (D-26),
  re-execution of the subject, and the D0-T08-a causal gap (kept open by the PMO decision of 2026-12-02).
- One reading rule to review: for D0-T08-c, `effects_at_first_receiver` is added to `effects_total`.
- It is not an independent witness, not a human review, not a qualification, and it lifts no HOLD.

The workflow `.github/workflows/rv003-d0bc-mechanical-verifier.yml` runs it on a GitHub
runner once `d0bc-source.json` holds an HTTPS URL for the archive (or one is given at dispatch).
While the URL is null, the verify job is skipped: nothing is verified.

**Relation to PR #147.** #147 re-executes the original harness of the 17/11 B3 campaign
(archive `231c44ae…`, 93 sub-cases) to check that its outcomes reproduce. This tool executes
nothing: it checks the internal consistency of the 18/11 D0BC archive (`08c05aab…`, 94 sub-cases).
They do not cover the same archive, the same oracles or the same question; neither replaces the other.
