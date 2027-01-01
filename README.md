# TENIR-Gov · The Execution Control Plane for Agentic AI

> **It decides whether what AI wants to do is allowed to become real.**

**TENIR-Gov** is an Execution Control Plane for agentic AI. It governs the transition from a machine-generated decision or intent to a consequential execution: deterministically, at runtime, with a hash-chained record of each decision.

TENIR-Gov occupies one precise layer: the **runtime boundary between decision and action**.

It does not replace an LLM, an identity system, an observability stack, a policy repository, or an enterprise governance program. It provides a deterministic control surface that can be placed **after reasoning and policy evaluation, and before consequential execution**.

> *AI can reason autonomously. TENIR-Gov controls whether that reasoning is admissible for execution.*

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/downloads/)
[![Governance CI](https://github.com/skiredj-prog/tenir_governance/actions/workflows/tenir-ci.yml/badge.svg)](https://github.com/skiredj-prog/tenir_governance/actions/workflows/tenir-ci.yml)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.21264802.svg)](https://doi.org/10.5281/zenodo.21264802)

---

## Release status

| | 5.7.7 | 5.7.8 (current release) |
| --- | --- | --- |
| **Published** | PyPI, 2026-12-16 · tag [`v5.7.7`](https://github.com/skiredj-prog/tenir_governance/releases/tag/v5.7.7) · merged into `main` on 2026-12-15 as `3963a965eb126054749759ad17db36a773f6551b` | PyPI, on the date shown there · tag [`v5.7.8`](https://github.com/skiredj-prog/tenir_governance/releases/tag/v5.7.8) |
| **Archive** | No Zenodo archive and no version DOI: cite the all-versions DOI [10.5281/zenodo.21264802](https://doi.org/10.5281/zenodo.21264802) (the badge above), or the tag | The same |
| **What it is** | A bounded technical release for a controlled pilot on one host and one governor process. **It contains the `StripeProvider` defect described below** | 5.7.7 with that defect corrected, two smaller corrections and up-to-date documentation. The declared status is the same: `INDEPENDENT_REVIEW_NOT_ESTABLISHED`, `HOLD_REG`, `CONFORMANCE_PROMOTION_HOLD` |
| **What it is not** | Not REG-certified · not qualified for general production · no multi-host deployment while FM-20 is open · no exactly-once guarantee for external provider effects · no independent review established | The same |
| **REG qualification** | On hold. The 13 December run measured `21499b3` against the REG Conformance instrument `80c2963f777edf80da7f892a135238811c89f94b` in a pinned environment: exit code **2**, `conformance_status = INCOMPLETE`, `certification_status = NOT_CERTIFIABLE`. See "Measured state of 5.7.7" below | On hold. The figures of 5.7.7 do not carry over to 5.7.8 |
| **Upgrading** | Some 5.7.6 callers must change. The composition client requires a declared τ_K and its source at construction. Callers must also handle revised decisions and `InvalidArgumentError`. Read "Upgrading from 5.7.6" in the [changelog](CHANGELOG.md) before upgrading | From 5.7.7, nothing to change in the calling code. From 5.7.6, the changes that 5.7.7 requires |

**If you use `StripeProvider`, upgrade.** In every version from 5.3.1 to 5.7.7, an operation whose reply was lost could be settled by the payment of another operation: confirmed although nothing was paid for it, or closed as failed, with its budget given back, although it was paid. The "Security" part of the [changelog](CHANGELOG.md) says how, what to check before you reconcile older operations, and what to do if you cannot upgrade. Callers of 5.7.6 who cannot yet meet what 5.7.7 requires have 5.7.6.1: 5.7.6 with this correction alone.

**5.7.8 is the commercial reference**, in place of 5.7.7. Publication, CI success and deployment qualification are distinct. With `TENIR_ENV=production`, the kernel API refuses to start unless `TENIR_DEPLOYMENT_MANIFEST` names a manifest that verifies against the installed version, and Raft must be disabled in that manifest.

### Measured state of 5.7.7

Bound to the pair subject `21499b3bbc4dd44c9b3df5394de9bf0bc9fe3c11` × instrument `80c2963f777edf80da7f892a135238811c89f94b`, run in a pinned environment (CPython 3.12.3, hash-pinned dependencies, OCI image `sha256:5bcab94b2e45fbe8175975cd75a8198c8bf4b0097d882a37ccf20f029f52476f`) on 2026-12-13:

* **Exit code 2**, `conformance_status = INCOMPLETE`. An exit code of 2 is not a PASS.
* Of the harness's 61 rows: **21 PASS**, 29 not specified, 4 outside the declared perimeter, 3 not applicable, **3 implementation gaps** (`CT-R4-004a`, `CT-R4-007`, `CT-R3-002`), 1 exercised by a check, **0 FAIL**. The perimeter actually exercised is **25 rows of 61**. The row labelled `EXERCISED_BY_CHECK` is outside the exit-code calculation, and a PASS states that the vectors exercised found nothing, not that a guarantee holds everywhere.
* `certification_status = NOT_CERTIFIABLE`, and `release_claim_ready` is false.
* **No independent human review has been established.** Reviews by the author and by AI assistants are neither independent nor a certification.

These figures belong to that pair and that run. They are not transferable to another commit, 5.7.8 included, without a replay. See the [release declaration](docs/5.7.7-release-declaration.md) for the instrument limitations, separate coherence findings and outstanding decisions.

Every document of this repository is classified in the [documentation index](docs/README.md): current, reference, historical or experimental.

---

## Try it in five minutes

Python 3.10 or later. The walkthrough needs no model, network access, account or provider credentials.

```bash
python -m pip install tenir-governance==5.7.8
python -m tenir_governance.quickstart preflight
python -m tenir_governance.quickstart run --output booking-demo
python -m tenir_governance.quickstart verify booking-demo
```

`preflight` reports `TENIR-Gov 5.7.8`. From a checkout, `python -m pip install -e .` runs the same walkthrough.

The walkthrough books a synthetic hotel room and loses the provider's reply. TENIR-Gov keeps the operation `UNKNOWN`, refuses a second dispatch, then finds the original receipt through a status lookup and resolves the operation as `CONFIRMED`: one dispatch, one synthetic booking. Run it again with `--keep-unknown` and a new output directory to see the operation stay `UNKNOWN` when no receipt can be found. The evidence files are unsigned and synthetic; `verify` checks their local consistency only.

Next steps: the [developer quickstart](docs/GETTING_STARTED.md), then the [agentic governance guide](docs/agentic-governance-guide.md), whose examples run as tests (`tests/test_guide_examples.py`).

TENIR-Gov is the maintained product. The HOLD prototype, an earlier hackathon implementation, keeps its own results. REG is the separate specification and qualification framework. See the [product and claims policy](docs/PRODUCT_IDENTITY.md) and the [migration inventory](docs/HOLD_MIGRATION.md).

## Three-Sentence Pitch

1. **Problem:** Models reason and agents propose actions, but a consequential action needs a runtime decision about whether it is admissible before execution.
2. **Solution:** TENIR-Gov provides a deterministic execution-control layer at the decision → action boundary, with explicit policy thresholds and fail-closed defaults.
3. **Evidence and limits:** The line includes a two-kernel composition, operation suspension (HOLD) and provider reconciliation, payload binding, and single-host SQLite WAL budget accounting; 5.7.7 added a mandatory declared τ_K, domain checks, a thread-safe ledger and full verification by default before each governor dispatch claim; 5.7.8 corrects how the payment of a lost Stripe operation is found again. Its tests and distribution checks run in CI; they are not an independent certification, do not prove external provider effects, and do not establish multi-host fault tolerance (C3).

---

# Positioning

TENIR-Gov is expressed at three levels:

| Level                       | Question                              | Formulation                                                                                                  |
| --------------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| **Category**                | What is it?                           | **The Execution Control Plane for Agentic AI**                                                               |
| **Architectural primitive** | What is distinctive about the design? | **Constitutional Execution Membrane**                                                                        |
| **Core promise**            | What does it provide?                 | **Deterministic, fail-closed control at the decision → execution boundary, with auditable decision records** |

The category describes where TENIR-Gov sits.

The architectural primitive describes the control boundary implemented by the system.

The promise describes the operational property without implying that TENIR-Gov replaces the rest of an organization's governance stack.

---

# What TENIR-Gov Is / Is Not

| TENIR-Gov **IS**                                         | TENIR-Gov **IS NOT**                                |
| -------------------------------------------------------- | --------------------------------------------------- |
| A runtime execution-control layer                        | A full enterprise AI-governance suite               |
| A deterministic admissibility evaluator                  | An LLM or autonomous reasoning engine               |
| A policy-driven execution gate                           | A prompt filter                                     |
| A model-independent control surface                      | A model-evaluation benchmark                        |
| A decision layer with a hash-chained audit trail         | A replacement for IAM or API security               |
| A complement to existing governance and security systems | A replacement for observability or drift monitoring |
| Independently deployable as a lightweight kernel         | A requirement to adopt the complete TENIR stack     |

---

# Why Runtime Control Matters

Agentic AI introduces a distinction between **producing a decision** and **executing that decision**.

Current governance guidance increasingly emphasizes runtime boundaries, constrained autonomy, technical controls, and meaningful accountability. For example, Singapore's IMDA [Model AI Governance Framework for Agentic AI](https://www.imda.gov.sg/resources/press-releases-factsheets-and-speeches/factsheets/2026/updated-model-ai-governance-framework-for-agentic-ai), updated on 20 May 2026, addresses assessing and bounding the risks of agents, meaningful human accountability, and technical controls across the agent lifecycle.

TENIR-Gov addresses one implementation layer within that broader landscape:

> **the runtime decision about whether a proposed transition is admissible under the active control policy.**

It does not claim that runtime admissibility alone constitutes complete AI governance.

---

# Product Architecture

TENIR-Gov has one deterministic Core with additional control and analysis capabilities around it.

```text
                         TENIR-Gov
                 THE EXECUTION CONTROL PLANE
                              │
             ┌────────────────┴────────────────┐
             │                                 │
             ▼                                 ▼
   CONSTITUTIONAL CORE                CONTROL & VALUE MODULES
             │                                 │
   ┌─────────┼─────────┐              ┌────────┼─────────┐
   │         │         │              │        │         │
   ▼         ▼         ▼              ▼        ▼         ▼
Policy    Admissibility  Hash-chained  NSL      VPS       EVP
Engine     Decision       Ledger     Policy  Forensics  Analytics
   │                                        (R5 only)
   ▼
PASS / FLAG / HOLD / HARD_VETO
   │
   ▼
Dispatch gate
   │
   ▼
Consequential Action
```

## Core

The Core provides:

* deterministic policy evaluation;
* admissibility scoring;
* `PASS / FLAG / HARD_VETO` scoring outcomes, and `HOLD` from the composition;
* configurable thresholds;
* execution-gating semantics;
* append-only, hash-chained decision records (unsigned, kept in process memory); and
* API access.

The lightweight kernel is the `tenir_kernel` Python package, shipped in the PyPI distribution with the `tenir-kernel` command. It is designed to remain independently deployable from the broader middleware surface.

## Modules

The repository also contains additional components for policy authoring, validation, forensic analysis, integration, and value-protection workflows.

These modules should not be interpreted as changing the authority of the Core.

In particular:

> **EVP consumes governance records read-only. It has no write path back into the Core and cannot alter an admissibility verdict.**

This separation prevents downstream valuation or analytics signals from becoming an implicit control input to the execution decision.

## Which path you are using

| Path | Entry point | In the PyPI package | Default behaviour | Governed-path controls apply |
| --- | --- | --- | --- | --- |
| **Governed execution** | `DualKernelGovernor`, `DualKernelCompositionClient` | Yes | `FLAG` at best on the default path; a FLAG is held unless the policy declares its conditions | Yes: FLAG conditions, `option_space`, signed proofs of non-execution, mandate re-validation, full ledger verification at the dispatch claim |
| **Monitoring client** | `TENIRGovernanceClient` with `PolicyEngine` | Yes | `SHADOW_PASSIVE`: reports, never blocks; favourable defaults when inputs are missing | No |
| **Kernel CLI and API** | `tenir-kernel`, `tenir_kernel.api` | Yes | `SHADOW_PASSIVE` unless `ENFORCE` is selected; the API needs a bearer token of at least 32 characters | No (scoring only) |
| **R4 and R5 runtimes, legacy kernel archive** | `r4/`, `r5_hardened/`, `r5_wired/`, `tenir-kernel.zip` | No (repository only) | Historical and experimental | No |

Name the path, the version and the source revision when you report a behaviour: the three shipped paths do not give the same answer to the same inputs.

---

# Core Decision Model

The scoring kernel computes:

```text
S = K / (P × V + ε)
```

Where:

| Symbol | Meaning                                         |
| ------ | ----------------------------------------------- |
| `K`    | Current system capacity                         |
| `P`    | Action pressure                                 |
| `V`    | Action velocity (`velocity` in the API): volatility or consequence exposure |
| `ε`    | Stability floor; canonical value: `1e-6`        |
| `S`    | Calculated admissibility score                  |

The formula is an implementation construct of the policy model. It should not be interpreted as a universal measure of safety, risk, or organizational capacity.

### Kernel verdicts

With the default kernel policy (`tenir_kernel.KernelPolicy`):

| Condition                                              | Kernel verdict | Disposition in `ENFORCE` | Disposition in `SHADOW_PASSIVE` (default) |
| ------------------------------------------------------ | -------------- | ------------------------ | ----------------------------------------- |
| `S ≥ flag_below` and no constraint violated            | `PASS`         | `allow`                  | `allow`                                   |
| `hard_veto_below < S < flag_below`, or a soft constraint violated | `FLAG` | `allow_with_alert`  | `allow_with_alert`                        |
| `S ≤ hard_veto_below`, or a hard constraint violated   | `HARD_VETO`    | `block`                  | `allow_with_intended_block`               |
| A coordinate or a required human verification is missing, and nothing measured is conclusive (5.8 line; `HARD_VETO` before) | `HOLD` | `hold` | `allow_with_intended_hold` |

Default thresholds of `tenir_kernel.KernelPolicy`:

```text
epsilon          = 1e-6
hard_veto_below  = 0.75
flag_below       = 0.90
```

The constraints are the facets of the kernel's reference geometry (authority floor, context-fit floor, irreversibility-authority boundary, evidence-quality floor, load-capacity envelope).

On the governed path, the adapter runs the kernel in `ENFORCE` mode and the composition adds its own `HOLD`, kept with the operation: a scoring `HARD_VETO` refuses the operation, a FLAG stands only under declared conditions, and missing evidence leads to `HOLD` unless a conclusive veto applies.

Thresholds are **policy parameters**, not universal constants.

Institutional deployments should calibrate them against their declared operating constraints, action classes, and review requirements.

---

# Fail-Closed Semantics

The governed path is designed around a fail-closed control posture at the decision boundary.

Where the active policy determines that a request falls outside the admissible operating region, the composition produces:

```text
HARD_VETO
```

A `HARD_VETO` is not a recommendation. It is the negative execution disposition under the active policy: the operation is refused and reserves no budget.

For a well-formed request with no conclusive veto, if evidence is insufficient or a FLAG states no condition, the composition produces `HOLD`: the operation waits for a complete re-adjudication. The governor checks τ_K (`hold_tau_k_seconds`) at the relevant transitions. A deployment can call `expire_hold` to reject an unresolved operation once the bound is exhausted. Since 5.7.7, `DualKernelCompositionClient` **refuses to construct** without a declared τ_K and its source; the library governor `DualKernelGovernor` still accepts a policy without one, for tests and instruments, which is a declared limit and not a deployment path.

The wider system may additionally implement review, escalation, recovery, or alternative handling according to its deployment profile.

---

# Use the Governed Execution Path

```python
from tenir_governance import (
    Agent, CompositionPolicy, DualKernelGovernor, MembraneState, Passage,
    Resource, ScoringKernelAdapter, TransitionMembrane,
)
from tenir_kernel.kernel import TenirKernel


def make_governor(policy):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=100.0))
    state.register_agent(Agent(agent_id="agent-1", authority_score=0.9))
    return DualKernelGovernor(
        ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state), policy=policy
    )


def adjudicate(policy, **measures):
    passage = Passage(passage_id="p-1", idempotency_key="op-1", agent_id="agent-1",
                      action_type="booking", amount=20.0)
    result = make_governor(policy).adjudicate(
        passage, resource_id="budget", amount=20.0, **measures
    )
    return result["composed_decision"], result["operation_state"]


# Illustrative values, not an assessment of any agent or action.
# Since 5.7.7, omitting irreversibility_materiality leaves that measure unknown.
# In this example no other measure establishes a conclusive veto.
measures = dict(pressure=0.2, velocity=0.2, capacity=0.9, authority=0.9,
                context_fit=1.0, evidence_quality=1.0,
                irreversibility_materiality=0.0)
reviewed = CompositionPolicy(flag_conditions=("an operator reviews the booking",))

print(adjudicate(CompositionPolicy(), option_space=0.9, **measures))  # ('HOLD', 'hold')
print(adjudicate(reviewed, option_space=0.9, **measures))             # ('FLAG', 'reserved')
print(adjudicate(reviewed, **measures))                               # ('HOLD', 'hold')

without_irreversibility = {k: v for k, v in measures.items()
                           if k != "irreversibility_materiality"}
print(adjudicate(reviewed, option_space=0.9, **without_irreversibility))  # ('HOLD', 'hold')
```

1. With the default policy, the FLAG is held: the policy declares no condition under which a FLAG may authorize.
2. With a declared condition, the FLAG admits the operation and reserves its budget. Its dispatch will need the acknowledgement `flag_conditions_met={"an operator reviews the booking": "<how it was met>"}`.
3. Without `option_space`, the call is held for insufficient evidence.
4. Omitting `irreversibility_materiality` holds this booking. The 5.7.6 default was `0.0`. Since 5.7.7 a missing value is unknown. A conclusive veto, such as measured capacity of zero, still takes precedence.

On the 5.8 line, an operation that waits also returns `result["hold"]`: every cause with its code, the evidence it needs, what ends the wait and who can end it, plus the deadline when the policy declares a τ_K. `resume_existing(key)` returns the same after a restart.

The [guide](docs/agentic-governance-guide.md) continues with dispatch, the acknowledgement, signed proofs of non-execution, mandate re-validation and the resolution of a HOLD.

## Defaults that change what a caller sees

| Default | Effect | What to declare |
| --- | --- | --- |
| `CompositionPolicy()` declares no `flag_conditions` | Every FLAG composes to `HOLD`. On the default path the scoring kernel returns `FLAG` at best, because four axes are never measured (`cooperative_control_score`, `trajectory_risk_score`, `manipulation_risk`, `drift`): a deployment that declares no condition admits nothing | `CompositionPolicy(flag_conditions=(...))`, then `flag_conditions_met={...}` on `dispatch` |
| `option_space` omitted | Without a conclusive veto, `HOLD` (`INSUFFICIENT_EVIDENCE`). Supply the missing measurement with `resolve_hold(..., option_space=...)` | The measured `option_space` |
| No `attestation_verifier` | After dispatch, no caller-supplied proof of non-execution is accepted: `fail()` returns `False`, the operation moves to `UNKNOWN` and keeps its budget | `HmacAttestationVerifier({key_id: secret})` (HMAC-SHA256, keys of at least 16 bytes) or `Ed25519AttestationVerifier` (needs `cryptography`), and proofs signed with `sign_non_execution_attestation` |
| `revalidate_mandate_at_dispatch=True` | Dispatch can be refused if a previously registered agent is gone, a required delegation no longer holds, an in-memory resource is missing or no longer covers the amount, or the recorded policy version differs | Keep it on: `False` restores the 5.7.5 behaviour and is a documented weakening |
| `hold_tau_k_seconds=None` | `DualKernelCompositionClient` refuses to construct (`ValueError`). The library governor still accepts it, and a HOLD then waits without a time bound | `CompositionPolicy(hold_tau_k_seconds=..., hold_tau_k_source="...")`, derived from your own SLAs and field measurements |
| `admission_validity_seconds=None` (5.8 line) | An admission never expires by itself | The time during which an admission may be dispatched. Past it, dispatch refuses and closes the attempt |
| `irreversibility_materiality` omitted | Unknown, yielding `HOLD` unless a conclusive veto applies. The 5.7.6 default was `0.0` | The measured value, or `0.0` if that is what you stand by |
| A finite measure outside `[0, 1]`, a boolean or a non-numeric value | `InvalidArgumentError` (`INVALID_ARGUMENT`) before registration; since 5.7.8, for a very large integer too. `None`, `NaN` and `±inf` are unknown and lead to `HOLD` unless a conclusive veto applies | Normalize measurements and pass `None` for missing data |
| `ledger_full_verification_at_dispatch=True` | The whole hash chain is re-verified before every dispatch claim, under the quarantine gate: linear in the ledger, once per claim | Keep it on; `False` leaves the full verification to the caller's `verify_ledger()` |
| Registry without `store_path` | Operation records live in process memory | `DurableOperationRegistry(store_path=...)` |
| `receipt_signer=None` (5.8 line) | No signed receipt is issued | `ReceiptSigner({"key-id": ed25519_private_key, "key-id-pq": ml_dsa_65_private_key})`, extra `receipts`; the second key is optional |
| `HashChainedLedger` | Decision entries are SHA-256 hash-chained, without key or signature, in process memory | Keep your own durable, signed record if you need one |
| Monitoring client and kernel API | `SHADOW_PASSIVE`: a `HARD_VETO` is reported as `allow_with_intended_block`, a kernel `HOLD` as `allow_with_intended_hold`, and nothing is blocked | `operating_mode="ENFORCE"` (client) or `TENIR_MODE=ENFORCE` (API), or the governed path |

## Known limits of this line

Each limit below was observed on the code of this line or is stated in the [changelog](CHANGELOG.md). Read "Scope, known limits and trust boundaries" there before any pilot.

- **One host, one governor process.** Multi-host is refused in 5.7.x while FM-20 is open; Raft is for development and test nodes configured with loopback addresses, and its port still listens on every interface of the machine: keep it reachable by the members only (see the [security policy](SECURITY.md)). Not exercised: the SQLite WAL backend under concurrent processes, and clock skew between processes.
- **No exactly-once external effect.** A lost provider response leaves the operation `UNKNOWN` until a reconciliation through the provider establishes the outcome. On the 5.8 line, `adjudicate(..., operation_id="invoice-42")` names the business operation: a second attempt under another key waits while the first may have had its effect, and is refused once it had. Without that name, only an identical non-empty payload is recognised.
- **`StripeProvider` has no recorded run against Stripe itself.** It sends neither a customer nor a payment method, and its `timeout_seconds` has no effect: the Stripe SDK applies its own, 80 seconds by default.
- **`budget_coordinator` does nothing.** `DualKernelGovernor` accepts this argument and never uses it. The one that makes a durable backend hold the budget is `consensus_backend`.
- **A proof of non-execution is a signature, not an observation.** A valid signature shows that the holder of a declared key attested; it does not show that the provider was observed.
- **FLAG conditions are acknowledged, not verified.** The runtime refuses the dispatch until each declared condition is acknowledged and records the acknowledgement; whether the condition was met remains the deployment's supervision.
- **Authority is the governor's own state.** Re-validation at dispatch checks the agent's registration, the delegation, the in-memory budget limit and the policy version. There is no mandate object with an action scope, a per-mandate ceiling or an expiry, and the governor does not read the `capabilities` fields of `Agent` and `Delegation`. τ_K, when declared, bounds the time spent in `HOLD`, not the validity of an admission.
- **Revocation is local.** Removing an agent changes the in-memory state of one governor; nothing propagates it to other processes.
- **The decision ledger is not signed.** Its SHA-256 chain has no key: whoever can rewrite a complete copy can produce another consistent history.
- **Measures are taken as supplied.** The runtime does not check the freshness, provenance or mutual consistency of the measures it receives. Since 5.7.7, for a well-formed request, the absence of a mandatory measure leads to `HOLD` unless a conclusive veto governs.
- **`ledger_valid` in a decision is an incremental check.** Since 5.7.7 it re-hashes only the entries appended since the previous verification. An alteration inside the already verified prefix is seen by the full verification — `verify_ledger()`, or the verification run before every dispatch claim — not by this field.
- **The durable registry rewrites its whole store at every transition.** Its cost grows with the number of records (measured 2026-11-23: 0.95 s per HOLD at 1 000 records). An incremental store is planned, not shipped.
- **An audit can close an integrity incident without the quarantine gate.** `verify_ledger()` takes the ledger lock only; taking the gate there is deferred to 5.8.0 (author's decision of 2026-11-24).
- **Leaving `ESCALATED` is not authenticated.** `authorize_exit` accepts any identity and authorization string; `cancel_escalation` asks for none. Releasing the quarantine lock does require a configured verifier.
- **Policy validation relies on `assert`.** Under `python -O`, `CompositionPolicy.validate()` accepts invalid values.
- **Records written before 5.7.6.** A `RESERVED` record without admission terms dispatches as a `PASS` admission, with no FLAG acknowledgement to check.

---

# Install and Entry Points

```bash
python -m pip install tenir-governance              # governed path, monitoring client, CLIs
python -m pip install "tenir-governance[api]"       # adds the HTTP API of tenir-kernel serve
python -m pip install "tenir-governance[raft]"      # adds PySyncObj (development/test only) and cryptography (Ed25519)
python -m pip install "tenir-governance[receipts]"  # 5.8 line: signed decision receipts (Ed25519, ML-DSA-65)
python -m pip install "tenir-governance[test]"      # adds the pytest tooling, to run the suite from a checkout
```

## Kernel CLI and API

```bash
tenir-kernel demo                      # validates and adjudicates the bundled sample object
tenir-kernel adjudicate object.json    # adjudicates your own schema 1.2 runtime object
```

The HTTP API needs the `api` extra and a bearer token of at least 32 characters. It listens on `127.0.0.1:8000` by default:

```bash
export TENIR_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
tenir-kernel serve &
TENIR_SERVER_PID=$!
```

Once the server reports that it is ready, run the request in the **same shell** so it uses the token generated above. The request wraps a schema 1.2 runtime object in `runtime_object`.

```bash
EXAMPLE=$(python -c "from importlib.resources import files; print(files('tenir_kernel.examples') / 'quickstart_runtime_object.json')")
curl -s -X POST http://127.0.0.1:8000/api/v1/adjudicate \
  -H "Authorization: Bearer $TENIR_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"runtime_object\": $(cat "$EXAMPLE")}"
```

When the local demo is over, stop the server you started with `kill "$TENIR_SERVER_PID"` and clear the shell variables with `unset TENIR_API_TOKEN TENIR_SERVER_PID`.

The response carries `decision`, `execution_disposition` and `execution_allowed`. On the 5.8 line a `HOLD` also carries `hold`: what is missing and who can supply it. The kernel keeps no state, so that `hold` has no deadline; submit the completed object again. The API runs in `SHADOW_PASSIVE` unless `TENIR_MODE=ENFORCE`.

## Monitoring client

```python
from tenir_governance.sdk import TENIRGovernanceClient, GovernanceEvent

client = TENIRGovernanceClient()   # SHADOW_PASSIVE: reports intended blocks, blocks nothing

result = client.adjudicate(
    GovernanceEvent(
        pressure=0.7,
        velocity=0.5,
        capacity=1.2
    )
)

print(result.to_business_payload())
```

The monitoring client computes S, its trajectory and a CES state, and returns a disposition. It does not reserve budget, govern a dispatch or apply the controls of the composition governor. Pass `operating_mode="ENFORCE"` to obtain `block` instead of `allow_with_intended_block`.

---

# Policy Profiles

## Kernel Default Policy

| Parameter         |  Value |
| ----------------- | -----: |
| `epsilon`         | `1e-6` |
| `hard_veto_below` | `0.75` |
| `flag_below`      | `0.90` |

## Monitoring Client Policy

| Profile   | Factory                  | Purpose            |
| --------- | ------------------------ | ------------------ |
| `default` | `PolicyEngine.default()` | Canonical baseline |

No other policy factory ships with this package.

Default policy fingerprint (`PolicyEngine.default().fingerprint()`, checked by the CI policy gate):

```text
cb96dd8d35197ab0
```

Profiles are deployment configurations. They should not be interpreted as universal TENIR policy values.

---

# Auditability

On the governed path, each decision is appended to a `HashChainedLedger`:

* SHA-256 hashing;
* chained records;
* chain verification (`verify_chain()`).

The chain has no key or signature and lives in process memory. It provides **evidence of record integrity against accidental or partial modification**, not against an actor who can rewrite and rehash a complete copy.

The R5 server in this repository (not in the PyPI package) adds Merkle-based integrity structures, ledger verification and inclusion proofs.

A ledger does not, by itself, prove that a policy was correct, that an input was truthful, or that an action was appropriate. Those are separate governance and assurance questions.

---

# Test Suite

Test counts belong to a run, a test selection, a platform and a source revision; they are not universal release guarantees.

* **5.7.8:** its test counts and file hashes are not written here, because this page was written before its release run. The run is the one of tag `v5.7.8` in the [release workflow](https://github.com/skiredj-prog/tenir_governance/actions/workflows/release.yml), and PyPI shows the SHA-256 of each file.
* **Release run of 5.7.7** ([run 49710533380](https://github.com/skiredj-prog/tenir_governance/actions/runs/49710533380), tagged checkout `a959dc3`, Python 3.12.16, `.[api,test,raft]`): Raft integration suite 81 passed, 0 skipped; full suite 1686 passed. The Raft suite overlaps the full suite: do not add the two counts.
* **Distribution files of 5.7.7 on PyPI:** wheel SHA-256 `a3695dacd8b87f49b2de2e0e9a03ce58f0937ae694d73ee95c115965871e25d8`; sdist SHA-256 `dd3dab5ff2962b479a343a4f93b3facac562a3b2c5fed529d3cde2e8e85ef78e`.
* **From the published 5.7.7 sdist** (unpacked, Python 3.12, `.[api,test,raft]`, 2026-12-24): 1685 of 1686 pass. As in 5.7.6, the sdist does not ship `docs/agentic-governance-guide.md`, which `tests/test_guide_examples.py` reads; since 5.7.8, a `MANIFEST.in` includes it.

* **Release run of 5.7.6** ([run 44830243402](https://github.com/skiredj-prog/tenir_governance/actions/runs/44830243402), tagged checkout `1881c90`, Python 3.12.16, `.[api,test,raft]`): Raft integration suite 81 passed; full suite 1457 passed. The Raft suite overlaps the full suite: do not add the two counts.
* **From the published 5.7.6 sdist:** 1456 of 1457 pass. The sdist does not ship `docs/agentic-governance-guide.md`, which `tests/test_guide_examples.py` reads.
* **Distribution files of 5.7.6 on PyPI:** wheel SHA-256 `dd1fe76b0d725484bc67a280204cad337dc4997e0e59fc2423a4615ca4d87791`; sdist SHA-256 `5bddd63cded2cd2e7f4b71399083086a5cc92622d85d4db81a427ea1b4c67a71`.
* **Python versions:** the release workflow runs Python 3.12 and the CI gate on `main` runs Python 3.11. Python 3.10 is supported by the package metadata but not exercised by CI.

* **Pinned replay of the 5.7.7 line** (commit `21499b3bbc4dd44c9b3df5394de9bf0bc9fe3c11`, CPython 3.12.3, hash-pinned dependencies, extras `api,r5,test,raft,ep02`, 2026-12-13): full suite **1 686 passed, 0 failed, 0 skipped**; coverage of the delta since `940864d` 244 of 246 statements, the two uncovered lines being `tenir_governance/composition/governor.py:4204` and `tenir_governance/deployment_safety.py:32`. The repository CI on that commit reports all its checks successful. None of this is a qualification: see "Measured state of 5.7.7" above.

To repeat a release test selection, use its published tag. The pinned replay of `21499b3` above used a different revision and set of extras.

```bash
git checkout v5.7.8
python -m pip install -e ".[api,test,raft]"
python -m pytest tests/test_raft_backend.py -q
python -m pytest tests/ -q
```

These commands exercise the tagged checkout; they do not produce a production-readiness certificate. Record PASS/FAIL/SKIP, JUnit output, selected test paths, operating system and Python version before publishing any count. If coverage is needed, execute and archive a **separately configured** coverage run, naming its omitted paths, measured package and exact source SHA.

Older statements of 733 tests or 96% statement coverage are **not** measurements of 5.7.6 or of any later release and should not be carried forward.

---

# CI Validation

The repository includes policy and invariant validation:

```bash
tenir-validate --policy default
tenir-validate --policy default --json
```

`default` is the only policy the validator accepts. The command checks it against the repository's defined invariants.

Conformance to these checks should not be interpreted as proof of organizational governance maturity or production suitability.

---

# Experimental and Historical Components

The repository contains components from earlier R4/R5 development stages and experimental runtime work. They are **not in the PyPI package** and do not carry the controls of the published releases since 5.7.6:

* `r4/`: R4 monitoring components;
* `r5_hardened/`, `r5_wired/`: R5 hardened runtime and integration layer, including VPS runtime surfaces, NSL grammar and graph integrations;
* `interface/`: an operational interface prototype;
* `tenir-kernel.zip`: the earlier standalone kernel, kept as an archive.

Their presence in the repository does not mean that every component is part of the minimal deterministic kernel or has the same implementation status.

## R5 server

From a checkout, with Docker: copy `.env.example` to `.env`, replace every placeholder secret, then run `docker compose up -d --build`. The service listens on `127.0.0.1:8000`.

Without Docker:

```bash
python -m pip install -e ".[r5]"
export TENIR_POLICY_PROFILE=default TENIR_OPERATOR_ID=operator-1
export TENIR_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export OATH_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
PYTHONPATH=r5_hardened/IRON_OMEGA_R5 uvicorn r5_hardened.IRON_OMEGA_R5.r5_server:app --host 127.0.0.1 --port 8000
```

`TENIR_POLICY_PROFILE=default` is required: the server's built-in fallback profile no longer exists in the package.

| Endpoint                          | Method | Purpose                                    |
| --------------------------------- | ------ | ------------------------------------------ |
| `/api/v1/adjudicate`              | POST   | Submit an intent for governance evaluation |
| `/api/v1/oath/sign`               | POST   | Operator oath/signature operation          |
| `/api/v1/transition`              | POST   | Operating-mode transition                  |
| `/api/v1/ledger/verify`           | GET    | Verify ledger integrity                    |
| `/api/v1/ledger/proof/{entry_id}` | GET    | Retrieve an inclusion proof                |
| `/health`                         | GET    | Service health                             |
| `/ws/vps`                         | WS     | VPS runtime stream                         |

Every `/api/v1/` endpoint needs `Authorization: Bearer $TENIR_API_TOKEN`.

## CES State Model

The monitoring client and the R5 server classify a Cognitive Engagement System (CES) state:

```text
REST
  ↓
METABOLIZING
  ↓
TENSION
  ↓
SIGNAL_CONFLICT
  ↓
COLLAPSE
```

with a recovery path from `SIGNAL_CONFLICT` toward `METABOLIZING`.

CES is an internal and experimental state model. The governed path does not use it, and it is **not required to understand or execute the core admissibility calculation**.

| State             | Description                              |
| ----------------- | ---------------------------------------- |
| `REST`            | Stable state                             |
| `METABOLIZING`    | Pressure being absorbed / monitored      |
| `TENSION`         | Elevated attention state                 |
| `SIGNAL_CONFLICT` | Competing signals requiring adjudication |
| `COLLAPSE`        | Critical intervention state              |

---

# Integration Position

TENIR-Gov is designed to complement adjacent infrastructure.

| Layer                 | Primary question                                       | Typical function                 | TENIR-Gov distinction                                                |
| --------------------- | ------------------------------------------------------ | -------------------------------- | -------------------------------------------------------------------- |
| **Identity / IAM**    | Who is allowed to request?                             | Authentication, authorization    | TENIR evaluates the runtime admissibility of the proposed transition |
| **API Gateway**       | Can the request reach the service?                     | Routing, rate limiting           | TENIR evaluates the action under active policy/state                 |
| **Policy Engine**     | Does the request satisfy declared rules?               | Rule evaluation                  | TENIR adds a runtime admissibility layer                             |
| **LLM Guardrails**    | Is generated content/action representation acceptable? | Content and model-level controls | TENIR provides an execution-boundary decision                        |
| **Observability**     | What happened?                                         | Monitoring and telemetry         | TENIR can decide before execution and record the decision            |
| **Execution Control** | Should this transition become real now?                | Runtime enforcement              | **TENIR-Gov**                                                        |

TENIR-Gov is therefore not positioned as a replacement for these systems.

It is an additional control layer at the **decision → execution boundary**.

---

# What TENIR-Gov Does Not Claim

TENIR-Gov does not claim that:

* the admissibility formula is a universal safety metric;
* a hash chain or a Merkle ledger proves the correctness of a decision;
* deterministic execution control eliminates all agentic-AI risk;
* a `HARD_VETO` guarantees physical prevention in every deployment;
* the kernel replaces identity, authorization, cybersecurity, observability, or enterprise governance;
* repository test coverage represents complete operational assurance;
* any 5.7 release is REG-certified or qualified for general production;
* a successful CI run, a test count or a code coverage figure establishes a qualification;
* an external provider effect happens exactly once.

These distinctions are intentional.

The purpose of TENIR-Gov is narrower:

> **make the decision to cross from autonomous reasoning into consequential execution an explicit, policy-controlled runtime event.**

---

# Scientific / Research Context

TENIR-Gov is part of the broader TENIR research and engineering program concerning runtime admissibility, autonomous systems, governance boundaries, and preservation of decision integrity under pressure.

This repository implements the **deterministic governance spine**.

Broader TENIR concepts and ontological structures may appear in research materials and future releases, but they should not be inferred to be implemented by this package merely because they exist in the broader framework.

---

# Citation

Cite the version you used. For 5.7.6:

```text
Skiredj, A. (2026).
TENIR-Gov: Governance Middleware for AI-Enabled Operational Systems (Version 5.7.6).
Zenodo.
https://doi.org/10.5281/zenodo.24408212
```

5.7.7 and 5.7.8 have no Zenodo archive and no version DOI: cite the tag, or the exact commit you used. Cite `21499b3bbc4dd44c9b3df5394de9bf0bc9fe3c11` for the 13 December measurements. Later revisions require their own evidence.

The all-versions DOI [10.5281/zenodo.21264802](https://doi.org/10.5281/zenodo.21264802) identifies the series and resolves to the latest version; it is not a version-specific archive. For reproducibility, also give the exact Git tag or commit.

A machine-readable citation is also provided through `CITATION.cff`.

---

# License

Apache License 2.0.

See [LICENSE](LICENSE).

Copyright © 2026 Abdelaziz Skiredj / TENIR Labs
