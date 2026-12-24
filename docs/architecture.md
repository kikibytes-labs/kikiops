# Architecture

The controller, not the model, decides when another task starts.

```text
Manual task / GitHub read-only intake
                 |
                 v
       SQLite durable task queue
                 |
   ready by severity then enqueue order
                 |
        exclusive controller lock
                 |
      demo or opted-in read-only runner
                 |
     validate structured agent report
                 |
  complete | waiting CI | waiting owner |
  failed | interrupted | superseded
                 |
       next independent ready task
```

## State machine

- ready → running: atomic SQLite transaction and exclusive process lock.
- running → complete / waiting CI / waiting owner / failed / interrupted / superseded.
- non-running PR pending evidence → superseded when new exact head/base/check fingerprint arrives or PR closes.
- failed / interrupted / waiting CI / waiting owner → ready only by explicit operator retry.
- Global pause holds all new dispatch. Task-level blocking does not hold unrelated work.
- Session unit cap is explicit and persistent; operator resume is required after the cap. Idle watch sleeps without asking the model. The cap is a conservative initial budget decision, not a way to evade platform limits.

GitHub status rollup is only intake evidence, not proof of full CI. The controller rechecks fingerprints around PR analysis, but does not certify merge candidates. It deliberately does not automatically fetch, rebase, create branches, execute CI, or write to GitHub. New PR states create independent task keys; completed old reports remain for audit.

## Scoped proposal path

A proposal task pins a local base commit and exact existing file paths. The model receives a read-only snapshot and returns replacement data, never a shell command. The validator reconstructs a unified diff with exact original digests, verifies clean application on disposable copies, and stores the patch by SHA-256 outside the codebase. In one SQLite transaction, the author is marked waiting for owner and a separate reviewer task is queued. Review verifies patch bytes, original content and current local base. A reviewer report is advisory, not approval; the original task remains pending owner action. Actual test execution remains disabled; an owner can prepare a private exact plan for the separate draft publisher. The controller never invokes the publisher.

The controller reserves a live dispatch in the usage table atomically with task claim. A rolling 24-hour budget survives restarts, plus the existing invocation cap. This is a dispatch counter, not a monetary or token meter.

## Extensibility

All managed projects use one allowlisted per-project mapping with independent task dedupe. Local manual tasks need only a Git checkout; GitHub intake is an optional adapter. The analysis runner interface accepts an immutable task record and returns a structured JSON report. Future integrations can be added behind the same interface without requiring a specific language, build framework, codebase or Git hosting provider.

The current worker produces only a constrained in-memory patch proposal. A separate operator publisher verifies the exact approved diff and private destination, then may open a draft PR using appropriately scoped credentials. Live publication is disabled by default and has not been exercised against GitHub. A different identity should own independent review and merging. Owner approvals must be scoped and recorded, not inferred from repository or model text.

## Verification matrix

| Capability | Preview |
|---|---|
| Queue continuation with waiting tasks | Deterministic test |
| Dedupe, priority, exclusive dispatch lock, recovery, quota and job caps | Deterministic tests |
| GitHub transition/closure handling | Mocked responses |
| Generic skill path and owner-review gate | Deterministic test |
| Codex-shaped subprocess, exact-patch generation/handoff and rolling cap | Offline integration tests |
| Real Codex login, plan entitlement and live inference | Not verified |
| Draft publisher scope, stale/private destination and replay checks | Simulated transport tests |
| Real GitHub permissions and exact CI / merge candidate validation | Not verified; no live writes |
| Signed releases, deployment, product behavior changes | Not supported |
