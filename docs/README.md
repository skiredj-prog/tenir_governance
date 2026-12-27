# Documentation index

This index classifies every document of this repository. The current release is
**TENIR-Gov 5.7.8** (PyPI, tag `v5.7.8`). `main` carries the 5.8 development
line, which is not released.

Four classes:

- **Current** documents describe the published release and are updated with each release.
- **Reference** documents are decisions or contracts. They are not rewritten: a revision is a new file.
- **Historical** documents are records bound to a date or a commit. Their content is kept as written. Read them as the state of that date, not as the current state.
- **Experimental** documents describe work that is not in the PyPI package.

## Current

| Document | What it covers |
| --- | --- |
| [README](../README.md) | Release status, installation, measured state, test suite |
| [Getting started](GETTING_STARTED.md) | Install from PyPI, quickstart walkthrough |
| [Agentic governance guide](agentic-governance-guide.md) (FR) | Two-kernel composition, with examples run as tests |
| [Security policy](../SECURITY.md) | Supported versions, reporting, FM-20, deployment rules |
| [Changelog](../CHANGELOG.md) | Every release, newest first |
| [5.7.7 release declaration](5.7.7-release-declaration.md) | Status of 5.7.7: what is released, what stays on hold. 5.7.8 keeps the same status |
| [What 5.7.7 excludes](5.7.7-scope.md) | The three exclusions of the default governor, the same in 5.7.8 |
| [Caller contract: stale and contradictory measurements](caller-contract-stale-contradictory.md) | What the caller must do, since the runtime cannot detect it |
| [Threat model v1](threat-model-v1.md) | Covered controls and open risks, with a note on the releases since 5.7.6 |
| [Deployment boundaries](DEPLOYMENT_BOUNDARIES_V5.7.0.md) | Single-host boundaries and the production manifest, valid through 5.7.8 |
| [Product identity](PRODUCT_IDENTITY.md) | Product name, release identity, who owns which claims |
| [Contributing](../CONTRIBUTING.md) | How to contribute |
| [Citation](../CITATION.cff) | How to cite the software |

## Reference

| Document | Date | What it decides |
| --- | --- | --- |
| [HOLD / TENIR-Gov identity lock](../DECISION_HOLD_TENIR_GOV_IDENTITY_LOCK.md) | 2026-11-10 | HOLD and TENIR-Gov are distinct names |
| [HOLD capability migration](HOLD_MIGRATION.md) | 2026-11-10 | Inventory and migration contract; migration not complete |
| [Scope declaration](../tenir-gov-scope.md) | 2026-12-24 | Scope of TENIR-Gov 5.7.8: informed by REG-ARCH, which is not normative for it |
| [REG-ARCH note 5.1.1](../REG-ARCH_Note_2-Kernel.md) (FR) | 2026-12-14 | The two-kernel design is an implementation, not a REG-ARCH requirement |

## Historical

| Document | Date | Record of |
| --- | --- | --- |
| [90-day roadmap](ROADMAP_90_DAYS.md) | 2026-10-19 | Plan for 5.7.0, 5.7.5 and 5.8.0, with a status note of 2026-12-24 |
| [Roadmap v5.7.0](ROADMAP_v5.7.0.md) (FR) | 2026-10-24 | Backlog and sprint plan of 5.7.0 |
| [5.7.0 release qualification](release-v5.7.0-qualification.md) | 2026-10-24 | Pre-tag qualification of 5.7.0 |
| [5.7.0 post-release documentary status](POST_RELEASE_V5.7.0_DOCUMENTARY_STATUS.md) | 2026-10-24 | Documentation state after the 5.7.0 publication |
| [5.7.0 impact assessment: human authorization](IMPACT_ASSESSMENT_V5.7.0_HITL.md) | 2026-10-24 | Impact of human-authorization changes in 5.7.0 |
| [5.7.0 release impact](../RELEASE_v5.7.0_IMPACT.md) | 2026-10-30 | Short impact note for 5.7.0 |
| [5.7.0 exact-tag PyPI provenance](PYPI_PROVENANCE_V5.7.0_EXACT_TAG.md) | 2026-10-25 | Provenance audit of the 5.7.0 distribution |
| [5.7.0 internal due diligence closure](V5.7.0_INTERNAL_DD_CLOSURE_2026-10-25.md) | 2026-10-25 | Closure of the 5.7.0 internal review |
| [5.7.5 hardening backlog](V5.7.5_HARDENING_BACKLOG.md) | 2026-10-25 | Backlog for 5.7.5, which was never published |
| [PyPI artifact audit, 5.3.0](pypi-artifact-audit.md) | 2026-10-13 | Audit of the 5.3.0 distribution |
| [Hardening report 1.0.0-rc2](../HARDENING_REPORT_v1.0.0-rc2.md) | 2026-04-19 | TENIR 2C hardening delivery (R4 and R5) |
| [Kernel trajectory evidence note](../tenir_trajectory_evidence_note.md) | 2026-10-13 | A reproduced adjudication trajectory of `tenir-kernel` |
| [Manuscript](manuscript.md) | 2026-10-19 | TENIR-Gov paper draft (v5.4.4 era) |
| [Pitch deck](TENIR-Gov-Pitch-Deck.md) | 2026-09 | Pitch deck source, published by `deploy-pitch-deck.yml` |
| [Vision notes](notes-vision.md) (FR) | 2026-10-24 | Working formulations for vision and pitch |
| [Codex handoff EP-01 / EP-02](CODEX_HANDOFF_EP01_EP02_2026-10-24.md) | 2026-10-24 | Handoff of the EP work |
| [Archived developer scaffold](archive/developer-experience/5min_gate.py) | | Standalone simulation, replaced by the quickstart |

## Experimental (not in the PyPI package)

**EP-01, epistemic authority boundary:**

- [Boundary characterization](EP-01-epistemic-authority-boundary.md)
- [Canonical epistemic mapping](EP-01-canonical-epistemic-mapping.md)
- [Validation acceptance matrix](EP-01-validation-acceptance-matrix.md)

**EP-02, trust and commit binding:**

- [Trust and commit contract (draft)](EP-02-trust-and-commit-contract.md)
- [ADR: Profile S integration](ADR_EP02_PROFILE_S_INTEGRATION.md)
- [Profile S commit authorization](EP02_PROFILE_S_COMMIT_AUTHORIZATION.md)
- [Governor commit gate](EP02_GOVERNOR_COMMIT_GATE.md)
- [A2/A3 integration gate](EP02_A2_A3_INTEGRATION_GATE.md)
- [A2/A3 integration acceptance matrix](EP02_A2_A3_INTEGRATION_ACCEPTANCE_MATRIX.md)
- [A2/A3 acceptance review](EP02_A2_A3_ACCEPTANCE_REVIEW.md)
- [Local CAS crash and retry](EP02_CAS_CRASH_RETRY_CHARACTERIZATION.md)
- [Durable request outcomes](EP02_DURABLE_REQUEST_OUTCOMES.md)
- [External monotone CAS](EP02_EXTERNAL_MONOTONE_CAS.md)
- [Trust security boundaries](EP02_TRUST_SECURITY_BOUNDARIES.md)

**R4 and R5 components:**

- [R5 implementation package (wired)](../r5_wired/README_R5.md)
- [R5 implementation package (hardened)](../r5_hardened/IRON_OMEGA_R5/README_R5.md): an earlier copy of the same package, 21 lines apart
- [Developer experience](../experience/README.md)
