# Architecture

The controller, not the model, decides when another task starts.

```text
Manual task / GitHub PR or opted-in issue intake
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
- Opted-in issue pending evidence → superseded when text, label eligibility or pending base changes. Completed unchanged issue evidence is not repeated for unrelated base changes.
- Global pause holds all new dispatch. Task-level blocking does not hold unrelated work.
- Session unit cap is explicit and persistent; operator resume is required after the cap. Idle watch sleeps without asking the model. The cap is a conservative initial budget decision, not a way to evade platform limits.

GitHub status rollup is only intake evidence, not proof of full CI. The controller rechecks fingerprints around PR analysis, but does not certify merge candidates. By default it does not fetch; optional exact-revision preparation uses private disposable Git object storage, and never rebases, creates remote branches, executes CI, or writes to GitHub. New PR states create independent task keys; completed old reports remain for audit.

## Continuous background dispatch

The one-shot session unit cap still applies to foreground mode. Explicit background mode replaces that cap with the same persistent rolling 24-hour dispatch budget, never bypassing a quota or authentication failure. Each dispatch reserves one unit before execution. A quota, configured cap, timeout or explicit pause stops new dispatch; an operator must resume and start a new session. The local Mac plan never auto-installs, auto-restarts or schedules retries.

Idle loops wait at the configured polling interval, without model calls. A failed GitHub source is excluded for the rest of that session (other repositories/sources and queued work stay eligible). One global quota failure halts all dispatch. If every configured intake source is blocked, ready work drains and the controller exits. Source health transitions and the last recorded controller state/timestamp are stored privately; the timestamp is not proof of live process health.

Issue intake is explicitly label-scoped and read-only. The queue records exact text fingerprints and a pinned base, not the original text. A fresh eligibility/content/base check precedes and follows investigation. Completed unchanged issues are not churned on main updates. No automatic issue creation or patch generation follows intake. A verified exact revision is required. When explicitly enabled for an allowlisted GitHub project, missing PR/issue revisions may be read into a private disposable bare repository. Local Git reads disable lazy remote fetch; remote acquisition has a timeout, no prompt, no shallow history, and revalidates exact revisions and current intake evidence. Neither the managed checkout nor any remote ref is changed. Offline fixtures validate this path; real remote permissions, reachability and host disk/bandwidth limits remain unverified.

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
| GitHub PR and opt-in issue transition/closure handling | Mocked responses |
| Background continuation, intake failure isolation, quota stops and rolling cap | Deterministic tests |
| Exact revision preparation and stale evidence rejection | Local Git fixtures and mocked remote command; no actual remote fetch |
| macOS service plan and non-restart settings | Offline plan tests; no real launch |
| Generic skill path and owner-review gate | Deterministic test |
| Codex-shaped subprocess, exact-patch generation/handoff and rolling cap | Offline integration tests |
| Real Codex login, plan entitlement and live inference | Not verified |
| Draft publisher scope, stale/private destination and replay checks | Simulated transport tests |
| Real GitHub permissions and exact CI / merge candidate validation | Not verified; no live writes |
| Signed releases, deployment, product behavior changes | Not supported |
