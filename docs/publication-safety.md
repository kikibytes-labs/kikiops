# Public-source and private-runtime publication policy

## What is public

Only original generic KikiOps program code, generic skills, technical documentation, synthetic tests/examples, and reviewed security tooling listed in `public-manifest.txt`. No real managed project configuration, source snapshots, code proposals, reviewer reports, personal/work information, account identifiers, employer materials, credentials, or proprietary skills.

## What is private (never commit)

| Category | Storage / controls |
|---|---|
| Managed paths/repository IDs and configurations | Local config directory; owner restricted |
| Local validation plans, receipts, raw output tails, cleanup markers, temporary snapshots | Private configuration/state directories; never publish |
| Generated LaunchAgent plans and logs | Private state directory; contain local paths, never publish |
| Usage/queue/events, archived reviews, analysis results | Private SQLite state; no dashboard tunneling |
| Model snapshots, disposable Git revision storage, scoped source and patch proposals | Disposable snapshot or private proposal directory; no publishing into platform repo |
| Draft bundles | Private `drafts/`, mode 0600; inspect locally, transfer only to isolated owner publisher |
| Publisher config and approval receipts | Separate private OS account/config/state; never copy into platform source |
| Credential storage | OS credential store provided by user; never export credentials into code, logs, skill files, fixtures, or shell history |
| Personal data and personal-agent instructions | Entirely separate private runtime; not accessible to engineering automation |
| Sensitive-term denylist | Optional owner-maintained local file outside version control; never publish terms |

## Three protection layers

1. **Ignore:** `.gitignore` excludes common sensitive files, runtime data and build products. Ignore rules do not remove existing tracked files and cannot guarantee that all sensitive data is identified.
2. **Explicit allowlist:** `public-manifest.txt` lists every intended public source file. The public guard rejects unlisted and common prohibited paths, binary/oversized files and matching high-confidence credential patterns. Optional local terms help catch sensitive names; no matched contents are printed. New manifest entries need human review. Broad scanning or automatic skill discovery is prohibited.
3. **Pre-commit:** opt in to the versioned hook once per local clone by running:

```sh
git config core.hooksPath .githooks
```

The hook scans the Git index (not the unstaged working tree). To check the explicit source manifest when using a cloud/API publication path, run:

```sh
python3 scripts/check_public.py --worktree
```

The same scanner can be used for another project's own explicit manifest after reviewing its source and privacy model. The optional `--private-denylist` (or locally set `KIKIOPS_PRIVATE_DENYLIST`) points to a private file with one term per line. Do not store actual terms in this repo.

## Mandatory pre-publication review

- Verify the exact repository and intended visibility.
- Review the complete file manifest and diff against the previous public commit, including tests, docs, generated assets, configuration and metadata.
- Run the scanner on the exact intended bytes; confirm only explicitly approved files/modes are included.
- Require human review for data provenance, company-specific content and sensitive details that patterns cannot recognize. No scanner can guarantee absence of private information.
- Never rely on a hook alone: GitHub API changes, web edits, and bypass flags do not invoke local hooks. Apply the same manifest and content checks before those paths.
- If suspected exposure is found: stop publishing, notify the owner privately without repeating the secret, follow the credential provider's revocation/rotation process with the owner, evaluate Git history and downstream copies, and plan remediation. Do not force-rewrite history or alter permissions without authorization.

## Remote draft publication

Default: disabled. The operator must independently verify entitlement to model use and applicable GitHub Actions costs. Creating a branch or draft can trigger configured workflows even when it is not merged. No automatic allowance increases, CI reruns or blind retries.

When hosted CI is prohibited, the alternative format-2 draft plan binds the exact
workflow tree to an operator-reviewed private `no_hosted_ci_workflows` policy.
The operator attests that all publication-triggered workflows use supported
`push` or `pull_request` skip semantics. Do not enroll unknown, `create`,
`pull_request_target`, or other unsupported publication triggers. KikiOps checks
the actual remote workflow digest and default branch, includes `[skip ci]` in the
new commit, and reads back that message before creating the branch. Every new
write still requires a current exact base and unexpired approval. Configuration
or source changes require renewed review; no parser or digest can establish
external automation behavior. Concurrent external changes remain a race, so
coordinate repository writers. A skipped required check remains a merge blocker;
this path never changes settings or synthesizes a pass.


A plan includes exact base and patch/review digests; it expires after 24 hours. The separate publisher accepts only an explicitly approved digest and repository with a stable allowed ID, and verifies the repository is private. Public targets are deliberately refused by this adapter. The owner must inspect the complete patch before approval even for private targets. The secret-pattern gate is defense in depth, not DLP. The adapter verifies the remote exact base and original blobs; validates the complete resulting tree and parent; creates a new namespaced branch and draft; and stops if an observed prerequisite changes. It cannot eliminate races with concurrent external base updates or repository visibility changes. No merge, release, deployment, branch-protection or permission operation is implemented.

An operation journal is created before remote mutations; failures are not automatically retried. A partially created tree, commit, branch or draft may remain; inspect privately and resolve explicitly. This preview's publisher has been exercised against a simulated GitHub transport, not a real remote publication.


## Enrolled correction publication

An explicitly enrolled defect can now continue into a private publication outbox
once its independent LOW or MEDIUM proposal review, expected failing regression, and full
current correction validation are verified. Ordinary defect proposals still
cannot use the legacy draft command. Notebook text alone is not enrollment.
No check, test or model runs during evidence export.

After enrolling the correction-to-validation continuation, preview and enroll
its publication contract under the controller lock:

```sh
python3 -m kikiops publication-continuation-plan AUTHOR_TASK \
  --regression-check CHECK_NAME --assertion-marker EXACT_ASSERTION_LINE
python3 -m kikiops enroll-publication-continuation AUTHOR_TASK \
  --regression-check CHECK_NAME --assertion-marker EXACT_ASSERTION_LINE \
  --approve-digest EXACT_PUBLICATION_ENROLLMENT_DIGEST
```

The marker must identify an actual assertion: a terminal Python AssertionError
with one traceback, or one completed Dart/Flutter machine-protocol matcher
failure (protocol 0.1.1). Incidental printed text, runtime/fixture exceptions,
truncated machine streams, multiple failures, missing cleanup, expired evidence
and changed policy fail closed. Other test output formats need a reviewed
classification before they can supply this proof. The named regression must
pass afterwards on the correction. All applicable checks must have current
passes on the exact correction candidate and base in the approved environment.

The executing VM controller prepares a format-3 bundle without GitHub access.
Its durable outbox binds the original scoped task, controller, independent
executions, validation plan, workflows and assertion. Interrupted Git inspection
pauses dispatch until actual cleanup is inspected and recovery acknowledged.
Restart neither repeats tests nor spends model reservations. Changed or revoked
authority blocks an entry; it is not silently reenrolled.

The host publisher uses a separate private JSON file with fields `schema: 1`,
`state`, `limactl`, `vm`, `source`, `config`, `project`, and `enrollment`, matching
the fixed Lima transport used by the integration broker. `source` is the guest
KikiOps checkout; `config` is its private guest configuration. The enrollment has
exactly `schema: 1`, `controller_id`, `project`, `author_task`, `approval_digest`,
`repository`, `repository_id`, `account_id`, `workflow_tree_digest`, and
`publication_events: "push_pull_request_only"`. The operator must review the
actual workflow events and pin all IDs/digests. Keep this file outside source,
mode 0600, and keep its distinct publication state directory mode 0700.

```sh
python3 -m kikiops publish-enrolled /absolute/private/host-publication.json
```

Run this host continuation between bounded VM controller sessions; the export
refuses while another controller owns its lock. Before each new remote write,
the host rechecks the exact current VM export and authenticated account. It
retains the existing journal-before-send, exact remote base/tree verification,
private-repository restriction, skip-CI workflow policy and GET-only uncertain
outcome reconciliation. A saved export never authorizes new writes by itself.
The host also verifies that the created tree equals the validated correction.

After verified publication, the host records the exact receipt in the VM. A
published entry cannot export authority for another send, and a blocked entry
cannot be acknowledged as published. Keep uncertain or blocked entries for
private inspection. This acknowledgment does not queue integration or grant
merge permission: the separate current-candidate validation, final independent
review and serialized integration gates still apply. An operator can approve
those steps in advance with an
[integration continuation](solo-owner-integration.md#continue-a-published-correction).
