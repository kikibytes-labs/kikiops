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

The one-shot session unit cap still applies to foreground mode. Explicit background mode replaces that cap with the same persistent rolling 24-hour dispatch budget, never bypassing a quota or authentication failure. Each dispatch reserves one unit before execution. The configured model allowance filters only model work, preserving the separate local-validation allowance. Foreground runs exit at exhausted allowance; an explicitly watching controller sleeps with a `budget_wait` heartbeat and rechecks the original rolling reservations. Natural expiry restores capacity without refunding or deleting usage. An actual provider/API quota error, timeout, foreground session cap, recovery gate or explicit pause still stops all dispatch and requires operator inspection/resume. Older persisted pauses are not automatically cleared. The local Mac plan never auto-installs, auto-restarts or schedules retries.

Idle loops wait at the configured polling interval, without model calls. A failed GitHub source is excluded for the rest of that session (other repositories/sources and queued work stay eligible). One global quota failure halts all dispatch. If every configured intake source is blocked, ready work drains and the controller exits. Source health transitions and the last recorded controller state/timestamp are stored privately; the timestamp is not proof of live process health.

Issue intake is explicitly label-scoped and read-only. The queue records exact text fingerprints and a pinned base, not the original text. A fresh eligibility/content/base check precedes and follows investigation. Completed unchanged issues are not churned on main updates. No automatic issue creation or patch generation follows intake. A verified exact revision is required. When explicitly enabled for an allowlisted GitHub project, missing PR/issue revisions may be read into a private disposable bare repository. Local Git reads disable lazy remote fetch; remote acquisition has a timeout, no prompt, no shallow history, and revalidates exact revisions and current intake evidence. Neither the managed checkout nor any remote ref is changed. Offline fixtures validate this path; real remote permissions, reachability and host disk/bandwidth limits remain unverified.

## Local-only validation engine

The operator supplies a private, versioned plan with an explicit allowlisted project, locally present immutable Linux image ID, real local Unix Docker socket, command argv, conservative selectors, environment epoch/cache lifetime and CPU/memory/workspace/process/time limits. Preview and evidence inspection do not start tests. Execution requires separate acknowledgment: direct operator `--execute` or an explicitly approved exact local queue job. A model or PR text cannot queue validation, and no hosted workflow is invoked.

Queued validation requires a private per-project plan name, explicit global opt-in and digest/candidate approval. The queue pins project/repository/checkout/target, candidate/base, selection mode and plan digest, and rechecks them at dispatch. A local-only controller never starts model work or reads GitHub; a mixed controller uses the same exclusive queue lock and processes owner-approved jobs sequentially alongside analyses. Separate transactional rolling local dispatch reservations do not spend model units. Exhausted local capacity skips local jobs but does not block independent model work. Exhausted model capacity likewise skips model jobs before priority selection, so a high-priority author cannot starve approved local tests. Global pause/quota stops still apply. There is no automatic retry, arbitrary model-command execution or automatic PR test-job creation.

Exact full local evidence may wake one explicitly linked existing PR task in waiting-CI state. The previous review result is archived transactionally; no wake for targeted/incomplete/superseded/high-risk/owner-decision work. A ready reviewer checks the present exact full-plan receipt without starting a test; only bounded metadata is included in model input. The reviewer still must verify fresh PR/base and actual required checks. This is local advisory evidence, not a guarantee of behavior preservation or merge permission.

A candidate is identified by an exact already-present commit SHA and optional exact base. Compare ancestry and use a full plan by default. Targeted selection always includes core checks; any unclassified/shared/sensitive config change or unverifiable ancestry falls back to full. Git tree metadata and exact regular blob bytes are materialized in private temporary storage with size and count caps; reject missing objects, special files, symlinks, submodules and path collisions. No dependency downloads or managed checkout writes.

One local validation session per state directory, one fresh isolated container per check. Read-only source mount, bounded in-container tmpfs for writes, no network, no host/root privileges or credential mounts, no pulls, process/time limits. This requires a trusted local engine and operator-verified isolated host; container security is not independently certified. A private active-run marker must be reconciled before any further execution if cleanup cannot be confirmed.

Receipts are private local observations keyed by project, candidate/base, plan, validator version, engine/image identity and environment epoch. Pass reuse is limited to unexpired exact evidence; failed/blocked/interrupted work requires explicit retry. Targeted successes do not certify full coverage. Evidence-only lookup validates current plan/identity, does not execute. No merge authorization, remote status assertion or GitHub Actions trigger is produced. Full local passing evidence is an input to an independent review, not a substitute for repository-required remote checks or final-device/store gates. The read-only PR evidence handoff observes the exact PR and actual remote target before and after evidence-only lookup, rejecting any intervening head/base/reported status change. It distinguishes unavailable/incomplete local results and ambiguous remote rollups, never claims required remote checks verified, and has no merge mutation capability.

## Remote named-check evidence (explicit reads only)

The read-only policy inspector combines active effective branch rules with available classic status-check settings, scopes observations to exact PR/base and verified test-merge parents (or explicitly diagnostic head only), and reads the exact candidate's latest check runs and commit statuses. Required context/integration identity and same-name check/status ambiguity are assessed conservatively. Missing policy access, truncation, additional/unfamiliar validation rules or changed observations prevent a positive result. A denied classic endpoint is not evidence of an unprotected branch. No checks are triggered or published; no permission or configuration changes occur. Actual workflow/job/path applicability and all other merge/owner gates remain separate and unverified. The command is not part of routine intake polling.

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
| Queued local execution, separate reservations, once-only linked review wake and private evidence handoff | Real temporary Git, mocked container/model, SQLite recovery |
| Remote named-check rule evidence, app matching and candidate freshness | Mocked API response fixtures; no live workflow triggers or merges |
| PR local evidence handoff, freshness and rollup classification | Mocked reads and cached-evidence fixtures; no remote mutations |
| Exact local validation snapshots, targeted fallback, cache and cleanup gate | Git fixtures, simulated execution and local subprocess fixtures; no actual container engine |
| macOS service plan and non-restart settings | Offline plan tests; no real launch |
| Generic skill path and owner-review gate | Deterministic test |
| Codex-shaped subprocess, exact-patch generation/handoff and rolling cap | Offline integration tests |
| Real Codex login, plan entitlement and live inference | Not verified |
| Draft publisher scope, stale/private destination and replay checks | Simulated transport tests |
| Real GitHub permissions and exact CI / merge candidate validation | Not verified; no live writes |
| Signed releases, deployment, product behavior changes | Not supported |

The explicit merge-readiness command combines cached full-plan evidence for the observed synthetic merge candidate, remote named-check policy evidence, and GitHub review history using privately configured stable repository and disjoint account IDs. It requires the exact reserved integration ticket and revision, checks remote coordinates before and after assessment, and records the matching advisory result only if a final SQLite transaction confirms the slot is unchanged. Historical records survive restart but never authorize a later revision. It is not part of the worker loop and does not execute tests or publish anything. The advisory result requires independent manual review of all remaining gates; a distinct credential-isolated merge broker is not implemented.

The local UI uses an interactive-process ephemeral bearer and a deliberately minimized status projection, never raw task payloads or results. Full reports remain available only from the explicit private CLI. A lock clears browser data; stopping the dashboard invalidates its token. The HTTP service is local-only, not a distributed authentication service.

The provider adapter contract accepts the existing private disposable snapshot, structured result schema, task prompt and bounded config. Provider choice is made by project/role immediately before dispatch, recorded in private activity, and is independent of role skills, exact-source handling, report validation, patch validation, local CI evidence and merge gates. Codex is backward compatible; Claude Code uses restricted read-only CLI mode and separate subscription/host/no-overage opt-in. One durable reservation counter spans every provider. Under a standing autonomy policy, a run may use the other authorized provider when the configured one is nearly used up and the other is known to have enough left. No connector, arbitrary shell-configured adapter or any other provider fallback is allowed. Real Claude login, provider settings, isolation and billing remain unverified; the mixed-provider path is exercised by synthetic subprocess fixtures.

## Continuity evidence and crash boundary

Offline integration tests exercise multi-role work arriving during dispatch, CI/owner waits, rediscovered unstarted evidence, malformed intake lists, real separate-process lock exclusion, forced controller termination, durable usage reservation and explicit recovery. They assert no replay and continuation after cleanup acknowledgment. A crash cannot prove that a detached provider CLI or container stopped; the queue retains its reservation and refuses new dispatch until the owner verifies cleanup. Atomic pause/finish and persistent stop reasons reduce ambiguous state. This is not real-provider uptime, distributed locking, or cross-platform certification.

## Local dependency candidate lane

Owner prepares the candidate externally → immutable local plan (current target, ancestor head, full diff hash, manifest inventory) → exact-digest authorized reviewer-role task → dispatch revalidates the plan and base, materializes hash-verified regular blobs and screens source/prompt for credential patterns → read-only recommendation. No dependency resolution, remote freshness, CI success, independent identity or publishing authority is implied. Binary or oversized evidence fails closed. Duplicate approvals reuse the same queue identity. The separate model transport remains provider-independent.

## Intended contract versus defect proposals

Read-only roles may report a meaningful evidenced defect under either project policy. The default scoped patch lane remains behavior-equivalent. The separate evidence-backed proposal lane is explicitly owner-queued against the current local base and exact existing files; its approval digest binds project, author role, base, scope and private expected/observed contract evidence. Dispatch revalidates policy and digest; logical reviewer handoff retains the marker and evidence, and publisher admission rejects defect proposals independently of reviewer risk. No implementation or merge follows automatically. Transactional same-base overlap admission/retry and owner withdrawal avoid competing drafts while retaining review provenance and independent queue progress.


## Independent final integration lane

The explicit merge-train commands use a private SQLite reservation keyed by
repository/target, separate from the work/review queue and model usage counters.
Priority/FIFO admission, atomic compare-after-read reservation, and revision-
bound rebind/release protect cooperating local processes from competing final
integration. Active reservations persist through CI waits and restarts, never
expire automatically, and do not stall unrelated analysis/preflight. Observe
fresh remote PR/base metadata with read-only calls; changed/ambiguous observations
are not authorization. The [coordination protocol](merge-train.md) also describes
private single-writer handoffs for external scheduled agents; it cannot enforce
them from a local state directory. No remote writes or automatic CI are added.


## Approved correction continuation

An operator can enroll one existing evidenced defect author task with
`correction-continuation-plan` followed by `enroll-correction-continuation` and
the exact preview digest. Both commands take the project, author task,
`--regression-file` paths and optional `--max-object-mb`; enrollment also requires
`--approve-digest`. Enrollment binds the controller, author input, project/source,
regression scope, storage bound and private local-validation plan. It starts no
model or test. Historical notes and read-only tasks cannot enroll as corrections.

During an explicitly executing live or local-only controller session, the
continuation waits for the separate proposal review, verifies its execution
provenance, prepares the existing immutable regression/correction sibling
commits, and queues both existing local-validation jobs. Changed source, scope,
review or plan blocks continuation. Each actual test dispatch uses the existing
local allowance; no model unit is reserved by continuation. Demo mode is inert.
Pending continuations rotate through a bounded scan so unrelated work can proceed.
A separately enrolled [integration continuation](solo-owner-integration.md#continue-a-published-correction)
carries a published correction through final validation, review and export.

Inspection intent precedes every controller Git inspection. An interrupted
inspection requires verified cleanup and the existing explicit recovery
acknowledgment before rechecking its saved stage, unless the whole machine has provably
restarted since. Then an incomplete copy is deleted and prepared again. Otherwise a restart may reconcile a verified
completion receipt but never repeats incomplete preparation. Missing or invalid
completion pauses all dispatch for cleanup inspection, even if local validation
was disabled after interruption. Partial red/green admission reuses the exact
existing task identities and does not revive failed, completed or retried jobs.
The operator can withdraw the source proposal to revoke its continuation. The
patch and reviews stay, but a later controller run deletes the prepared copy.

The prepared copy holds the project's whole history, so reading it in full takes long.
KikiOps does that once and then remembers the result, bound to the exact preparation,
its receipt, and the identity, size, mode and change times of every file in the copy. Any
difference, or a change within the last two seconds, means a full read. A publication never
relies on an earlier one: the export the host requests before its first write to GitHub
reads the whole copy again, and only the requests before its further writes within ten
minutes may use that result. Approval, reviews, base, plan, environment and test receipts are
read again every time.

`validation_finished` means both local observations were recorded, not that the
expected assertion caused a failure or that the correction passed. Findings and
missing coverage still require inspection. This continuation does not grant
publication or merge authority, enroll new findings, or complete autonomous
cutover; those gates remain separate.
