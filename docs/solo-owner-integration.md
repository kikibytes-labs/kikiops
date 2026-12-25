# Solo-owner routine integration

The optional solo-owner mode separates author and reviewer **executions**, while
using one existing GitHub account. It does not create self-approvals on GitHub.
The older schema-1 account-separated `merge-readiness` diagnostic is unchanged.
Model workers remain read-only; a separate Mac process owns the GitHub write.
This mode is disabled unless private project and host enrollment files opt in.

## What the gate proves

The controller records a unique execution ID, input digest, selected provider,
terminal result digest and timestamps for every live model reservation. Retrying
creates a new identity. Demonstration tasks and legacy advisory reports cannot
supply merge permission.

A candidate must be exactly the completed author's bounded patch against the
current base, including every unchanged tree entry. Its head has that base as
its sole parent. Its merge candidate has ordered parents `[base, head]` and the
same verified tree. Full textual diff generation ignores binary attributes so
removed code remains visible to the reviewer. Changed workflow configuration
requires a renewed private spending-policy review.

Every check in the approved local plan must have a current full candidate pass.
A partial plan is not a substitute for the repository's applicable checks; the
operator must include platform, history, security and external evidence gates.
The runner validates receipts both before and after the independent review.
The reviewer must explicitly choose `merge`, report LOW or MEDIUM risk, and
report no product decision or blocking finding. `changes_requested`, `escalate`,
HIGH, UNKNOWN or incomplete work stays out of automatic integration. Reviewers
should escalate whenever owner judgment would be best.

The immutable operation binds the exact repository/PR/head/base/candidate/tree,
full-diff digest, policy, plan, test receipts, both task/execution identities and
controller enrollment. Expiry is bounded by both review and test lifetimes.
Before every first send, including resumed pre-send operations, the host requires
a current readback of its exact VM claim and revalidated VM authority/evidence.

## Private configuration and commands

Set a project's `integration_policy` to a distinct private sibling JSON file,
with its existing `validation_plan`. The policy has exactly these fields:

```json
{
  "schema": 2,
  "mode": "distinct_task_executions",
  "enabled": true,
  "repository": "example/example",
  "repository_id": 100,
  "base": "main",
  "account_id": 101,
  "validation_plan_digest": "REPLACE_WITH_EXACT_64_HEX_DIGEST",
  "workflow_tree_digest": "REPLACE_WITH_EXACT_64_HEX_DIGEST",
  "review_hours": 24
}
```

The placeholders intentionally fail validation. Verify actual numeric IDs,
applicable validation coverage and workflow spending behavior privately. The
workflow digest is the canonical SHA-256 of sorted workflow tree entries
`[[path, mode, type, blob_oid], ...]`. An unreadable branch-rules endpoint remains
unknown; this mode relies on GitHub enforcing actual rules during the explicit
non-bypass request, and never treats unknown settings as absent settings.

After preparing an existing PR, materializing its exact current test-merge
candidate, and obtaining full local evidence:

```sh
python3 -m kikiops queue-integration-review example AUTHOR_TASK \
  --pr PR_NUMBER --head EXACT_HEAD --base EXACT_BASE --candidate EXACT_CANDIDATE
# Dispatch the queued reviewer through the normal bounded live controller.
python3 -m kikiops prepare-integration example TICKET \
  --revision CURRENT_REVISION --review-task REVIEW_TASK
```

The final ticket must already be reserved through `merge-train`. Other tasks
remain claimable while validation, review or a remote merge is pending.
Preparation does not publish or merge anything.

The Mac's private broker configuration has `schema: 1`, a separate `state`
directory, absolute `limactl`, guest `source` and guest `config` paths, fixed
`vm` and `project` names, and an `enrollment` object. Enrollment contains
`schema: 1`, the verified VM `controller_id`, the same `project`, and the exact
project policy under `policy`. Keep configuration files mode 0600 and state
0700, outside source checkouts. Never place real IDs, policies or receipts in
this public repository. Lima calls one fixed bounded JSON command; no host
home, credential or state directory is shared with the VM.

```sh
python3 -m kikiops integrate-host --broker-config /private/path/broker.json
# Explicitly cancel only a confirmed claim that has never been sent:
python3 -m kikiops integrate-host --broker-config /private/path/broker.json \
  --cancel OPERATION_UUID
```

Each invocation processes one operation. It does not install a service, start a
schedule or increase a model budget. Host GitHub CLI authentication stays on the
Mac; provider and validation sandboxes receive no host write credentials.

## Crash and stale-operation behavior

The host persists claim intent, confirms the exact VM claim, then persists send
intent before one `PUT` to GitHub's versioned `merge-async` endpoint. The request
uses the exact head, merge commits, direct integration and `bypass_rules:false`.
Ordinary GitHub metadata reads retain the `2022-11-28` schema because its PR
response includes the required merge-commit identity; asynchronous merge calls
use `2026-03-10`. Losing either contract fails closed.
No settings changes, synthesized check statuses, admin bypass, direct main push
or hosted-test request exists. The merge commit includes `[skip ci]`; that marker
is effective only for supported triggers, so the exact workflow policy must be
reviewed before enrollment.

After send intent, recovery uses GET only. A timeout, missing response, pending
or unexpected queue admission never frees the lane or retries the write. Expired
asynchronous request IDs still permit exact PR/commit reconciliation. A verified
merge requires the exact head, ordered parents and reviewed tree; the actual
merge commit ID may differ from the synthetic candidate. The host persists the
terminal result before idempotent VM acknowledgment. Lost acknowledgments retry
only the acknowledgment. An unresolved host lane survives a VM reset.

A claim prevents manual VM rebind/release. Explicit cancellation is allowed only
for a confirmed pre-send host claim; its compare-and-set competes atomically
with send intent. Sent or uncertain operations cannot be cancelled. A lost
claim response or missing original VM may still require operator reconciliation;
never delete journals or recreate controller identity to clear a pending lane.

GitHub's API has no expected-base precondition. Serialization and final reads
protect cooperating writers; they cannot atomically fence an outside writer.
Post-merge verification detects changed parents/tree and retains the lane for
escalation. Do not describe this as a repository-wide lock.

## Cutover acceptance

This feature is the candidate-review/merge handoff. It does not yet supply an
autonomous audit-to-patch publication loop, install project toolchains, aggregate
missing platform evidence or automatically rotate snapshot credential reviews.
Offline tests exercise real disposable Git commits, an actual fixture regression,
controller reviewer dispatch and both SQLite journals; GitHub/Lima/provider
transports are simulated. They are not a live real-repository pilot.

Before replacing existing schedules, prove the complete intended workflow on the
actual isolated host and approved project, including discovery, correction,
regression, independent review and merge reconciliation. Confirm actual provider
allowance, all applicable local/platform checks and spending behavior. Then pause
future legacy runs, inspect/drain every in-flight run, transfer only unstarted
work with durable deduplication, and enable one owner for each role. Verify the
new worker heartbeat and rollback path before declaring cutover complete. Preserve
the paused legacy definitions and both journals; do not delete recovery evidence.
Deployments, releases, live-data mutations and product decisions require their
separate authority.

References: [GitHub merge API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request-asynchronously),
[asynchronous recovery](https://docs.github.com/en/rest/pulls/pulls#get-the-result-of-an-asynchronous-merge),
[workflow skipping](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs).
