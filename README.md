# TENIR-Gov 5.7.6.1

**This is 5.7.6 with one security correction, for deployments that cannot move to the current release yet.** For anything new, install the current release: `python -m pip install tenir-governance`.

TENIR-Gov is a Python runtime placed between the decision of an AI agent and its execution. It decides whether the action is admissible, reserves its budget and records each decision in a chain of hashes, unsigned and kept in process memory.

## What it corrects

With `StripeProvider`, an operation whose reply was lost could be settled by the payment of another operation: confirmed although nothing was paid for it, or closed as failed, with its budget given back, although it was paid. Every version from 5.3.1 to 5.7.7 is concerned. The corrected releases are 5.7.8 and 5.7.6.1.

Before you reconcile an operation that an earlier version left `UNKNOWN`, compare the amount and the date of the payment with the operation: a payment made by an affected version keeps the name its content gave it. The [changelog](https://github.com/skiredj-prog/tenir_governance/blob/v5.7.6.1/CHANGELOG.md) describes the defect, and what to do in a version that has no correction.

## Install

```bash
python -m pip install "tenir-governance==5.7.6.1"
```

Nothing has to change in the calling code. In production, set the `release.version` of the deployment manifest to `5.7.6.1`, or startup is refused.

## Moving to the current release

Since 5.7.7, the composition client requires a declared time bound for held operations (τ_K) and its source, and callers must handle revised decisions and `InvalidArgumentError`. Read “Upgrading from 5.7.6” in the [changelog of 5.7.8](https://github.com/skiredj-prog/tenir_governance/blob/v5.7.8/CHANGELOG.md).

## What it does not claim

- It is a technical release with bounded guarantees, for a controlled pilot on one host and one governor process. It is not REG-certified and not qualified for general production, and no independent review has been established.
- Multi-host deployment stays refused (FM-20). Raft is for development and test only, and its port listens on every interface of the machine, whatever address is configured: keep it private.
- No external effect is guaranteed to happen exactly once.
- `StripeProvider` has no recorded run against Stripe itself. The defect and its correction were tested with the Stripe SDK against a local simulator.

This release has no Zenodo archive and no version DOI: cite the tag `v5.7.6.1`.

Apache License 2.0. Copyright © 2026 Abdelaziz Skiredj / TENIR Labs
