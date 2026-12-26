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

The merge commit carries the pull request's title, cleaned, and `[skip ci]`.

Every check in the approved local plan must have a current full candidate pass.
The plan's `quick_checks` only decide what runs before the pull request. Its
`nightly_checks` run on the base instead and are required only from a repair of them.
A partial plan is not a substitute for the repository's applicable checks; the
operator must include platform, history, security and external evidence gates, and
list the ones it cannot run as `known_gaps`. Those are shown to the reviewers as
checks that did not run and are never evidence.
The runner validates receipts both before and after the independent review.
The reviewer must explicitly choose `merge`, report LOW or MEDIUM risk, and
report no product decision or blocking finding. `changes_requested`, `checks_needed`
(nothing wrong was found, but a check that did not run is needed), `escalate`,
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
# Explicitly cancel only an operation that has never been sent:
python3 -m kikiops integrate-host --broker-config /private/path/broker.json \
  --cancel OPERATION_UUID
```

Each invocation processes one operation. It does not install a service, start a
schedule or increase a model budget. Host GitHub CLI authentication stays on the
Mac; provider and validation sandboxes receive no host write credentials.

## Continue a published correction

The commands above can also be approved once, in advance, for one
[enrolled correction](publication-safety.md#enrolled-correction-publication):

```sh
python3 -m kikiops integration-continuation-plan AUTHOR_TASK --priority P1
python3 -m kikiops enroll-integration-continuation AUTHOR_TASK --priority P1 \
  --approve-digest EXACT_DIGEST
```

The digest binds the controller, project, publication approval, integration
policy, validation plan, priority and acquisition limits. A publication receipt
alone never starts this work, and enrollment never authorizes a merge.

Each `integrate-host` run handles one step. With no operation waiting, it reads
the enrolled PR and target branch, then hands the VM those facts and the exact
head and test-merge commits, at most 4 KiB each. The VM needs no GitHub access.
It accepts the commits only if their hashes, ordered parents and tree match the
validated correction. The remaining objects come from the correction's private
proof store, which is only read. Objects are added to the managed checkout's Git
database; its refs, index and files do not change.

The VM then queues a merge-train ticket and reserves the lane only when that
ticket is first. It never reserves another PR's ticket. Once reserved, it queues
full validation of the exact candidate, a separate final review, and one
immutable operation. Validation and review run in ordinary controller sessions
with their usual allowances, so run the host command between bounded sessions.

A changed PR or base, a failed check, a declined review, a withdrawal or expired
evidence blocks the work and frees its lane. Nothing retries automatically. Run
the plan command to see the status. Approving the current digest again reopens
blocked work, but completed validations and reviews are reused, not repeated. A
moved base, a declined review or expired validation evidence therefore needs a
new correction. An operation already claimed by the host keeps its lane until the
host acknowledges an outcome.

If the VM refuses a claim, for example after a withdrawal, the host keeps that
operation until you run `--cancel OPERATION_UUID`. The error names it. The VM then
makes the unsent export permanently unclaimable before the host frees its lane.

### Move the reviewed draft to ready

Publication creates a draft, and the broker always refuses to merge a draft. The
refusal names the operation. To move that PR out of draft, run:

```sh
python3 -m kikiops integrate-host --broker-config /private/path/broker.json \
  --mark-ready OPERATION_UUID
```

This needs `"ready_events": "push_pull_request_only"` in the private broker
configuration. Add it only after checking that the pinned workflows start on
`ready_for_review` solely through `pull_request`, which honors `[skip ci]`. Other
triggers, such as `pull_request_target`, ignore that marker.

The host first repeats every pre-merge gate, requires `[skip ci]` in the head
commit title and confirms that GitHub Actions reports no run for the head. It
journals the intent for that PR and head, sends one request, and reads the PR
back. If the outcome is uncertain, running the command again only reads; it never
resends, even under a new operation. If the PR is still a
draft then, inspect it and mark it ready on GitHub yourself, or cancel the claim.
Merging stays blocked until the transition is confirmed. Just before merging any
head whose title has `[skip ci]`, the host checks again for GitHub Actions runs,
however the PR left draft. This check does not prevent a run that starts later,
and it does not cover other CI services.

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
before sending, for a confirmed host claim or one the VM first makes unclaimable; its compare-and-set competes atomically
with send intent. Sent or uncertain operations cannot be cancelled. A lost
claim response or missing original VM may still require operator reconciliation;
never delete journals or recreate controller identity to clear a pending lane.

GitHub's API has no expected-base precondition. Serialization and final reads
protect cooperating writers; they cannot atomically fence an outside writer.
Post-merge verification detects a changed tree on the reviewed parents and
retains the lane for escalation. Different parents mean that other code landed
first or a person merged the PR another way. The lane is then released as
`merged_differently`, never as a reviewed merge. Do not describe this as a
repository-wide lock.

## Cutover acceptance

This feature is the candidate-review/merge handoff. Each correction still needs
its own explicit approvals unless [standing autonomy](standing-autonomy.md) is
configured. It does not install project toolchains, aggregate
missing platform evidence or automatically rotate snapshot credential reviews, apart from the explicit
byte-identical carry described in [standing autonomy](standing-autonomy.md).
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
