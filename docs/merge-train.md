# Coordinated integration lane (preview)

Parallel investigation, implementation, and local preflight should continue while final integration is serialized. Independent candidate review can also continue. The integration lane is a **coordination mechanism**, not automated merge permission, a distributed lock, or a GitHub feature.

## Protocol for operators and agents

- Use the existing project-specific authority, role, scope, budget and required-check policies. Eligibility, release severity and merge risk are separate. A reviewer/operator is the single integration slot owner; authors never self-approve or merge.
- Prepare independent changes and focused regressions before entering final integration. For a new PR that would trigger hosted CI immediately, coordinate publication with the reviewer first; avoid unneeded draft submissions/synchronizations while an earlier final candidate is being validated. Continue useful local/read-only work in the meantime.
- Queue prepared open PRs by explicitly assessed severity (P0 through P3), then arrival order. A blocked candidate can be explicitly deferred; do not starve unrelated prepared work. No speculative task or CI retry merely to keep the lane busy.
- Reserve a single candidate for its repository and target before any final synchronization or hosted validation. The slot persists across process restarts, including CI waits; never take another slot simply because a new worker starts or time has elapsed. Record the intended PR, exact head and target SHA. Reread the target and current checks before author synchronization, avoid rerunning an unchanged green workflow, and revalidate the current candidate once. The author updates only its own authorized branch, using version-aware non-force operations.
- If an actual urgent issue needs to go ahead, the reviewer explicitly preempts the existing slot with a disposition and reason in the private handoff, acknowledging that base-sensitive evidence may become stale. An external main update, head change, failed/incomplete CI, or unverified observation is not a green result. Retain or explicitly release the slot; never silently recycle earlier evidence. Rebind after reviewing the exact refreshed head/base, or defer if no useful current integration work can proceed.
- Run the existing independent diff, provenance, actual workflow/job/path, current exact head/base/merge candidate, owner authorization and release gates before a separately authorized manual merge. An exact previous pass may be reused only when the relevant gate explicitly accepts independently documented equivalent current evidence. This preview does **not** infer equivalence from disjoint paths or a green rollup: high-risk economy, security, privacy, concurrency, data, shared dependencies or incompatible behavior need applicable integrated evidence, including native/emulator/device evidence where required. Never rerun a green check just to produce activity, skip required checks, lower risk to merge, or bypass an applicable gate.
- Verify the exact PR merge outcome and current base; record it and release the reservation. Confirm the next integration candidate on current main. A deferred, failed or preempted ticket is not retried automatically. Preparation and unrelated work continue under the original scope and usage limits.

For independent scheduled agents not sharing the local controller database, use a **private operator-controlled** coordination record (e.g. private PR discussion or private shared project notebook). Keep one authoritative active slot per repository/target. The reviewer alone grants/rebinds/releases it; workers read the current record before any CI-triggering publication/update. No claim is made that GitHub or an external agent honors a local reservation automatically. Do not use a public project issue, commit, or example for a private queue. If that record is unavailable or ambiguous, defer final integration operations and continue other in-scope preparation; do not create competing reservations.

## Local controller commands

All commands use a configured allowlisted repository with a reviewer role. The slot is stored in the existing private SQLite state, keyed by repository name (case-insensitive) and exact target branch, not by provider or project alias. A local SQLite transaction and partial unique index serialize reservation attempts by cooperating processes using the same state directory. No cross-machine mutual exclusion or GitHub branch lock is provided.

```sh
python3 -m kikiops merge-train example enqueue 12 --head EXACT_PR_HEAD_SHA --priority P1 --acknowledge-preflight
python3 -m kikiops merge-train example status
python3 -m kikiops merge-train example reserve
python3 -m kikiops merge-train example inspect
```

Enqueue is an operator assertion that focused preflight and scope review were performed, not their proof. The command observes the open PR and current target without invoking tests. Identical active entries deduplicate; a different head/priority requires explicit disposition or a reservation rebind. Reserve selects the highest-priority queued ticket only when none is already reserved. An unchanged existing reservation is returned without a remote lookup. Status reads only local state. Inspect reads current PR and target metadata and compares them to the reserved coordinates; it reports rollup counts **not** actual required checks or candidate ancestry.

After an intentional refresh or external target move, only the slot owner may pin the new exact head and base (revision is printed in status). Earlier integrated evidence remains invalid until independently established for the new candidate:

```sh
python3 -m kikiops merge-train example rebind 1 --revision 2 --head NEW_HEAD_SHA --base CURRENT_BASE_SHA --acknowledge-invalidated-evidence
```

After independently verified merge (or an explicit non-merge disposition), release the ticket at its current revision:

```sh
python3 -m kikiops merge-train example release 1 --revision 3 --outcome merged
# Alternatives: deferred, withdrawn, failed, preempted
```

A merged disposition requires a remote observation of the reserved exact head in merged state. Non-merge dispositions are explicit operator choices; record the reason in the pre-existing private review record. Released history is retained; enqueue again only after a real new preflight/decision. Revision checks reject stale operator actions. No automatic TTL, preemption or retry. Recovery after a crash is to inspect the private reservation and independently reconcile active checks and any external merge; ambiguous remote state stays blocked. A single shared state directory is required; local files are not a cross-machine lock.

KikiOps does not create a branch, synchronize it, trigger CI, approve, merge, or release a product through this lane. Local validation and remote-check-evidence remain available during preparation. Final `merge-readiness` now requires `--ticket` and `--revision` for the reserved PR. It observes the exact open PR, head, target and synthetic candidate before and after its existing evidence checks, then transactionally verifies that the reservation did not change. Only a matching advisory result is recorded in private SQLite; failures leave the slot intact. No database write lock spans network reads, so other ready work continues. Both blocked and manual-review-required assessments are retained, bounded to 256,000 bytes each. `merge-train example evidence 1` reads the last 20 historical assessments for ticket 1 and explicitly does not check live remote state. A rebound revision cannot reuse old assessments. Records are observations, never merge tokens; a remote update after the final observation still requires an immediate independent recheck before any manual merge.

No live agent invocation, provider usage, CI expenditure, credential expansion, or new schedule is required by these commands. This capability is tested against real local SQLite with simulated GitHub observations, including concurrent reservations, release/rebind races, restart persistence and external base/candidate changes; it is not live GitHub or separate-host validation.

The authenticated local dashboard displays the active reservations and queued tickets (repository, target, PR number, ticket ID, priority, status and last local update). It shows at most 200 tickets, reservations first, and marks a truncated view. It neither initializes an unused lane nor reads GitHub, displays exact commit SHAs or released history, or offers a mutation control. Use `merge-train ... inspect` and the independent evidence commands rather than interpreting a recorded status as current CI or merge permission. Locking the dashboard clears the integration projection with the other private queue data.

The disposable `pilot` also verifies priority, persistence after reopening SQLite, drift detection without automatic slot replacement, and explicit continuation to the next ticket with simulated GitHub observations. The CLI regression exercises actual argument parsing and read-only adapter routing. The wheel verifier runs the pilot from an installed wheel outside the source checkout without downloading dependencies or invoking a provider.

The optional [solo-owner host broker](solo-owner-integration.md) adds an enrolled
merge operation after exact candidate review. Once claimed, it fences rebind and
release until terminal reconciliation or explicit confirmed pre-send cancellation.
The advisory commands and strict account-separated diagnostic retain their existing
semantics. No model result or historical advisory record is a broker permission.
