# KikiOps

Local-first software engineering orchestration with a durable, priority-ordered work queue.

KikiOps is a **0.14.0 local validation and merge-readiness preview**, not an autonomous production merge service. It keeps independent work moving after an agent finishes or a task blocks. It does not manufacture tasks, rerun CI, or try to circumvent model usage limits.

## Solo-owner routine integration

An opt-in [solo-owner integration mode](docs/solo-owner-integration.md) now supports
one GitHub account with separate controller-recorded author and reviewer runs.
An explicit routine-change decision and exact full candidate validation can feed
a separate Mac merge broker. Durable claims, single-send recovery and fresh VM
authority checks preserve the final integration lane across restarts. High risk,
product decisions and reviewer escalations remain blocked for owner judgment.
This is an offline-tested handoff; complete project cutover still requires the
real workflow and applicable toolchain/platform acceptance described in the guide.

## Standing autonomy

An optional private policy lets KikiOps find, group, fix, review and merge routine
corrections without per-fix approval. Business-logic and severe-risk changes wait
for the owner, and a plain-English log records the rest. See
[standing autonomy](docs/standing-autonomy.md).

## Coordinated final integration

The operator-controlled [merge train](docs/merge-train.md) reserves one final
integration slot per configured repository/target in the private queue. Prepared
PRs enter in priority/FIFO order; independent model work continues. The slot
survives restarts, records exact head/base revisions and explicit outcomes, and
requires a reviewed rebind if an external change invalidates evidence. There is
no automatic CI trigger or approval in the advisory lane itself; the optional
solo-owner broker has its own explicit policy and evidence gates. Neither lane
provides a repository-wide lock. The same protocol can be
used by separately scheduled agents through a private reviewer-owned handoff.

## Queue continuity and recovery

Unstarted PR/issue evidence that becomes current again is requeued once, without replaying completed or previously dispatched work. The controller drains independently eligible tasks even when another waits for CI or owner input. A foreground session cap, operator pause, recovery gate or genuine provider quota failure stops dispatch. Configured rolling allowances govern model and local work separately.

After an **unexpected** controller exit with a reserved execution still running, the next controller marks that task interrupted and persists a recovery gate. Verify that **all abandoned agent processes and local validation containers have stopped**, and inspect private receipt/snapshot cleanup before:

```sh
python3 -m kikiops --config /path/to/private/config.json resume --acknowledge-recovery
```

A session does this by itself only if [the whole machine has restarted since](docs/standing-autonomy.md#after-a-crash-or-a-lost-connection) and the engine reports no container of KikiOps.

Then start an explicitly authorized session. This does not retry the interrupted task, refund its reservation, or guarantee process cleanup. Retry it only by explicit choice after inspection. No automatic process kill, restart or usage-limit reset. The dashboard shows active role queues and recorded stop reasons (not live process proof).

## No-cost dependency scope triage

```sh
python3 -m kikiops --config /path/to/private/config.json dependency-plan PROJECT FULL_HEAD_SHA --base FULL_BASE_SHA
```

This read-only local command inventories recognized manifests, lockfiles and checksum/requirements files from exact committed Git trees. With a base, it lists files changed between the two snapshots, including deleted manifests and locks, and counts other changed paths. It supports common Node, Python, Dart, JVM, Go, Rust, Ruby, PHP, Swift, .NET and Deno conventions. Detection is heuristic, not a complete dependency graph; generated, renamed or nonstandard manifests require manual review. It never runs a package manager, resolves packages, queries advisories, downloads revisions, changes the worktree, dispatches an agent or certifies risk. Review actual versions, upstream evidence, usage, peer/SDK constraints and test coverage before any dependency PR. Package upgrades and lockfile mutation remain outside automated proposal scope.

### Owner-prepared dependency candidate review

When you already have a dependency update committed locally (prepared separately by an authorized owner or worker), bind its **exact full head SHA** and **current local target SHA** before queueing an independent reviewer-role task:

```sh
python3 -m kikiops --config /path/to/private/config.json dependency-review-plan PROJECT HEAD_SHA --base BASE_SHA
python3 -m kikiops --config /path/to/private/config.json queue-dependency-review PROJECT HEAD_SHA --base BASE_SHA --approve-digest PLAN_SHA256
```

The plan contains the digest and size of the entire bounded diff, recognized changed dependency paths and the count of other changed paths. Queueing requires the exact plan digest and deduplicates repeated approvals. Dispatch later revalidates the local target, candidate ancestry and exact diff before calling a configured, explicitly enabled agent; a changed local target invalidates the task. A binary, oversized or non-UTF-8 diff requires manual review. Review includes other source changes, not only the manifests. Neither command runs a package manager, validates upstream releases, starts CI, invokes a live agent, writes a branch or authorizes a merge. The existing live usage opt-ins and reservation limits govern any later separate dispatch. Local target evidence is not remote base freshness or independent authenticated reviewer identity. Do not interpret a report as approval. Generic patch/publication scopes now exclude the recognized dependency/build manifests, including alternative ecosystems and development requirements. Package resolution and authoring remain an operator/authorized worker activity outside this preview.

### Exact model source boundary

Analysis and proposal snapshots use the same hash-verified regular Git blob materializer as local validation, not Git archive export filters. This retains otherwise omitted files and literal committed bytes, and rejects submodules, symlinks and colliding paths. Each project's optional `max_snapshot_mb` (integer 1–2048, MiB) and `max_snapshot_files` (integer 1–50,000) bound model snapshots. Defaults remain 256 MiB and 50,000 files; invalid values, including booleans, fail configuration loading. All analysis and proposal lanes use these limits, including prepared remote revisions. The local validation plan keeps its separate approved byte limit. Oversized source fails before extraction/model dispatch; it is never truncated, filtered or automatically given a larger allowance.

Before writing blob contents, storage preflight checks the actual destination filesystem for the blob stream plus extracted content, framing and allocation overhead, retaining a 64 MiB free-space reserve. State capacity is checked before work and state/snapshot capacity is rechecked before either provider. Unavailable, read-only or insufficient storage blocks execution and pauses the controller without retrying another task; the existing conservative dispatch reservation remains spent. These observations cannot reserve capacity against other processes or enforce disk quotas. Remote Git history still has no hard byte cap.

High-confidence credential patterns in the snapshot or outbound prompt/diff and credential-shaped committed filenames are rejected without logging their contents. Whole-file screening uses a read-only memory map for nonempty blobs so larger authorized limits do not require a separate bytes copy. This is conservative screening, not a complete secret detector or DLP system. Use only source explicitly authorized for model processing and an isolated account. Large/sensitive projects require explicit scope review, never silent truncation.


## Resolve snapshot screening findings

`screen-snapshot PROJECT FULL_HEAD_SHA` inventories the exact local committed tree with the same limits and scanner used for dispatch. It never fetches, invokes a provider, changes the queue or applies a review. Exit 1 means findings remain blocked. The JSON contains paths, whole-file digests, rule names and byte/line coordinates, never matched values or excerpts. Credential-shaped names are redacted. Keep this report private; paths and file digests are still repository metadata.

Investigate each finding locally without sending its value to a model or testing it against a live provider. A test filename, apparent placeholder, low entropy or an expired credential is not proof of harmlessness. Trace provenance, consumers, injected transports and local-service guards. Actual or uncertain credentials remain blocked and need owner-led remediation; do not encode, split or remove evidence merely to evade scanning.

For **verified non-secret matches only**, an operator may prepare a private sibling JSON file and name it with the project's optional `credential_review` setting. Copy only `schema`, `project`, `repository`, `head`, `scanner_digest` and `findings` from the report. Add `classification: "non_secret"` and a substantive, value-free `evidence` explanation to each finding. Keep the file owner-only (0600), outside source and state. No command automatically approves findings. The operator owns the truth of the classification; the program cannot certify it.

Dispatch rescans all files and requires every exact finding, its whole-file digest, coordinates, project/repository, full commit and scanner rules to match the review. Changed commits, rules or incomplete records fail closed, unless the private file opts in to carrying byte-identical files as described in [standing autonomy](docs/standing-autonomy.md). There are no wildcard paths or ignored files; credential-shaped paths cannot be approved. The snapshot keeps every original byte. Inventory is capped at 1,000 findings; private review files are bounded at 32 MiB and each evidence explanation at 2,000 UTF-8 bytes. Exceeding any limit leaves source blocked. Filesystem failures report no original path. Local Git reads disable replacement objects so a reported commit cannot silently select a replacement tree. Reviews are never included in the model snapshot or prompt. Raw input values and scoped source are screened before JSON encoding, then the assembled prompt is screened again. Prompt/diff and public-publication scanning remain unconditional, so a proposal that includes a matching literal can still be blocked even when its source snapshot was reviewed.

## Project-level defect policy

Current behavior is not always intended behavior. The generic skills prioritize real functional failures, source/caller analysis, meaningful regressions and measured impact over cosmetic or test-only activity. Historic passing tests, owner silence and implementation details do not establish correctness.

The default project configuration remains `"defect_policy": "behavior_preserving"`. Every worker may investigate and recommend genuine defect corrections, even under that default; ordinary `propose` work is still behavior-equivalent. If an owner wants to permit narrowly scoped **defect proposals**, explicitly choose `"defect_policy": "evidence_backed_proposals"` for that project. Keep a separate reviewer role and the existing live proposal/usage opt-ins. This is not permission to implement, apply, publish or merge a behavior change.

Inspect policy without invoking a model:

```sh
python3 -m kikiops --config /path/to/private/config.json project-policy-plan
```

For each specific correction, create an owner-only (0600, unlinked) JSON evidence file outside all source checkouts, managed projects and controller state, using this generic shape:

```json
{
  "evidence_type": "reproduced",
  "expected": "The documented invariant",
  "observed": "The actual conflicting outcome",
  "contract_basis": "Specific public contract or other authoritative local evidence",
  "reproduction": "Exact reproducible sequence or falsifiable static trace",
  "regression_validation": "Proposed discriminating regression and unaffected cases"
}
```

Use `"contract_trace"` for a supported static mechanism not actually reproduced. Evidence fields are bounded, nonempty and screened for high-confidence credential patterns; don't include secrets or private personal data. The owner's assertion is not verified reproduction. The analyst must independently investigate the contract, distinguish proof from uncertainty and propose no change if ambiguous.

```sh
python3 -m kikiops --config /path/to/private/config.json propose-defect PROJECT correctness "Bounded defect correction" \
  --file src/example.py --base EXACT_CURRENT_LOCAL_BASE_SHA \
  --evidence /path/to/private/evidence.json --acknowledge-defect-proposal
```

This command queues one explicit scope, role, evidence and base-bound proposal digest. It starts no model or CI. Later authorized dispatch rechecks policy, scope, exact base and evidence binding; all ordinary protected-path, snapshot and usage limits still apply. The analyst can suggest only a local patch, which is checked for applicability and handed atomically to the separate reviewer-role task with exact evidence. No proposed code is executed; risk, contract, regression tests and application remain a manual owner decision. **Even a LOW reviewer recommendation cannot use the draft publisher for a defect proposal.** The logical reviewer role is not authenticated independent identity.

### Enroll one recorded finding

A finished `manual`, PR or issue analysis (including one waiting for the owner) can report findings, but a finding is untrusted text and never starts a correction. An operator can approve one finding as an exact, bounded correction:

```sh
python3 -m kikiops finding-correction-plan PROJECT SOURCE_TASK FINDING_NUMBER correctness "Operator-written title" \
  --file src/example.py --file tests/test_example.py --regression-file tests/test_example.py \
  --base EXACT_CURRENT_LOCAL_BASE_SHA --evidence /path/to/private/evidence.json
# Repeat the same arguments after reviewing the plan:
python3 -m kikiops enroll-finding-correction ... --approve-digest EXACT_PLAN_DIGEST
```

The digest binds the source task, its live execution and result, the exact finding text, the role, title, priority, files, separate regression files, base commit, operator evidence, object size limit, controller, project binding and private validation plan. All are rechecked at enrollment. The scope, title and evidence always come from the operator; the finding text is shown for review and is not passed to the author. The preview also shows the commit the analysis looked at and any correction already approved for the same text. HIGH or UNKNOWN risk in the selected analysis, credential patterns, tasks without live execution provenance, and results of proposals or of proposal, dependency and integration reviews are refused.

Enrollment queues the author task and its [validation continuation](docs/architecture.md#approved-correction-continuation) in one transaction, so a crash leaves both or neither. It needs the same policy as `propose-defect`, plus an approved local validation plan, and it runs no model or test. Repeating it returns the same task with its current status. One finding, even if several audits report identical text, gets one approval per base and only one unresolved correction. It can be approved again on a new base after `withdraw-proposal`, once the author task is superseded, or when the author finished without proposing a patch. Retrying a failed author does not restore its blocked continuation; withdraw it instead. Publication still needs its own [explicit enrollment](docs/publication-safety.md#enrolled-correction-publication), and merging its own gates.

### Avoid competing edits

Two unresolved same-project/same-base proposals cannot overlap existing file scopes; case differences are treated conservatively. Non-overlapping work continues. Exact duplicate queue requests return the same task. An unresolved owner proposal retains its scope until owner disposition or the local base changes. To abandon the local proposal without deleting its patch or reviews, or closing anything remotely, stop/pause any active controller and explicitly run:

```sh
python3 -m kikiops --config /path/to/private/config.json withdraw-proposal TASK_ID
```

Withdrawal refuses active author/reviewer execution, supersedes unresolved linked review tasks and keeps the patch and completed review history. A prepared copy of the project history, which nothing can use after a withdrawal, is deleted by a later controller run. It does not cancel an existing remote PR. Exact withdrawn work is not silently replayed; prepare fresh evidence/scope/base for a new task. Retrying interrupted/failed author work also respects conflict checks; waiting-owner proposals require disposition, not replay.


## Open the live Mac dashboard

Double-click **Start KikiOps.command** in this checkout. Leave the Terminal window open and paste its private access token into the local page. The launcher reads the absolute path of your private autopilot configuration from `KIKIOPS_AUTOPILOT_CONFIG`, or from the only line of `~/.config/kikiops/dashboard-path`. You can also run the command from this directory.

```sh
python3 -m kikiops dashboard --autopilot-config /private/kikiops/autopilot.json --port 8788 --open
```

Opening the dashboard only reads the enrolled VM. **Start KikiOps** starts one live autopilot cycle. Existing agent limits, review, offline checks, draft and merge rules still apply. It ends your own pause and one that KikiOps made itself, for example at a usage limit. The limits still apply. After an interrupted step, KikiOps first has to be sure that nothing of it still runs. **Stop KikiOps** pauses new VM dispatch after the active task, if a session is running. A dashboard cycle stops between host steps. A separately launched host and work already sent to GitHub may finish. Closing a tab leaves work running. Ctrl-C in the Terminal window stops the cycle after its current step, while a task already running in the VM finishes there. The Mac is kept awake only during a cycle.

**Overview** follows a finding or grouped fix from discovery through review, validation, publication and merge. Select a stage or the task count to inspect attempts. **CI progress** shows local results for the latest fix or merge candidate. Open a change to compare them with the test run before the fix. The dashboard never starts hosted CI.

The menu next to **Start KikiOps** decides what the next search looks for. **Auto** rotates through the project's categories and areas, and the page says what comes next. You can also pick one category, with or without one area, from what your policy lists. The choice holds for one search and then returns to Auto. It starts nothing by itself, need not wait for the next daily cycle, and comes after findings that are still open.

Every unfinished finding says what happens next, such as "Waits for an AI run, free at about 18:31". The answer comes from the rules that decide it. An open finding offers **Continue now**: it goes first, need not wait for the next daily cycle, and KikiOps starts if it is not running. The daily AI limit, `max_open_fixes`, counted attempts, reviews and checks stay as they are. Nothing starts by itself when an AI run becomes free: the next run after that time continues. A finding that KikiOps gave up on offers **Try again** with fresh attempts, also when its fix was right but nobody added the checks it needed. Work that a person took over does not.

After an interrupted step, **Check and continue** makes sure that no session, agent, Git process or container of it is left, and only then goes on. Otherwise it says what may still run.

Only held findings appear in the owner banner. **Approve & continue** starts the next cycle unless dispatch is paused. **Deny & rework** sends your note to the agent for another recommendation on the same finding. The controller retains its hold until you decide. **Deny & drop** ends the finding and keeps its history. Decisions are not possible while a session is running in the VM. A busy or changed decision can be inspected again after refresh.

The plain `dashboard` command remains a local monitor. See [dashboard security](SECURITY.md#local-dashboard-and-configuration-hardening) before enabling the Mac controls.

## Start locally (no AI calls)

Requirements: Python 3.12+ on macOS/Linux, Git for committed source analysis. The demo has no dependencies or credentials. Run from the repository directory:

```sh
python3 -m kikiops demo --serve
```

Open http://127.0.0.1:8787 in your own browser and paste the ephemeral dashboard access token printed in the interactive terminal. The fixture processes five tasks: one awaits CI, one awaits owner approval, and three independently complete. Re-running the fixture does not duplicate completed work. Lock clears the browser view; Ctrl+C stops the dashboard and invalidates its startup token. Demo queue is stored separately under `~/.local/state/kikiops-demo`.

Run the tests:

```sh
python3 -m unittest discover -s tests -v
```

## Check the intended local host (no model or GitHub calls)

```sh
python3 -m kikiops host-check --check-filevault
```

If you use a nondefault private config or state directory, pass `--config` before the command and `--state` after it. The command reads only file metadata, tool availability and (with explicit opt-in on macOS) boot FileVault status. It does not read config contents, open the database, inspect credential values, access a remote service, or enable live work. A FileVault-on report does not establish that the actual state volume or backups are encrypted. Missing state, unknown encryption, role credential separation, execution isolation and CI remain explicit manual gates; consult [local host security](docs/local-host-security.md). Exit zero means report produced without an observed unsafe permission, not host certification.

## Add a real repository

Create your local configuration outside the source tree:

```sh
mkdir -p ~/.config/kikiops
cp examples/config.example.json ~/.config/kikiops/config.json
chmod 600 ~/.config/kikiops/config.json
```

The application requires owner-only regular config files (0600), outside KikiOps source and managed repositories. Local reviewed generic skill overrides must also be owner-only regular files. Edit the config to point to an explicitly allowlisted local Git repository (any language/framework). Set `repository` to `owner/repo` only if you want GitHub read-only intake. Projects may use different base branches and roles. Keep live analysis, proposal generation and allowance acknowledgment disabled until reviewing the security notes below.

```sh
python3 -m kikiops add example correctness "Investigate recovery invariant" --priority P1
python3 -m kikiops status
python3 -m kikiops dashboard
```

The queue deduplicates manually submitted work by project/role/committed SHA/title. For GitHub intake, install and authenticate the GitHub CLI with **read-only repository access**. Then use:

```sh
python3 -m kikiops sync
```

Intake fingerprints PR number, exact head/base, author, draft and merge state, and check rollup. It supersedes obsolete pending reviews. This is not verification of actual required jobs or mergeability; intake has no GitHub mutation path. Required exact Git objects may be prepared manually or through the separately opted-in read-only revision adapter below. Missing objects, incomplete PR history, oversized diffs or unsupported symlink snapshots cause analysis failure rather than an invented review.

### Opted-in issue discovery

By default, issues are not ingested. Configure a dedicated existing issue label in the local project configuration, for example:

```json
{
  "issue_label": "automation-ready",
  "issue_role": "correctness",
  "issue_priority": "P1"
}
```

Only open issues with that exact label are eligible for read-only investigation. Restrict label assignment to trusted maintainers; applying the label does **not** authorize code changes, issue edits, feature work, external actions or publication. Review text for data sensitivity before applying it. The controller fingerprints issue text and pins the remote base, stores only metadata (not the original title/body), and rechecks the label, text and base before and after analysis. The report may still contain issue details and must remain private. Common credential patterns and oversized text block dispatch; this is not a comprehensive privacy detector.

Unchanged investigated issues are not repeated merely because unrelated main commits land. Changed issue text creates new evidence; closing or removing the label supersedes pending work. An identical formerly superseded issue may need a new explicit task. Pending issues are re-pinned when the base changes. Missing local commits are never invented; prepare exact revisions separately or explicitly enable the read-only adapter below. No labels or issues are created automatically.

### Optional missing-revision preparation

By default the controller uses already-present exact Git objects and does not fetch. If the dedicated host is approved for read-only repository access, the operator may set `fetch_missing_revisions: true` on a particular project with a GitHub repository configured. The adapter is used only for opted-in PR/issue analysis when exact local revisions or complete PR history are missing. It fetches the exact requested SHA(s) from the allowlisted GitHub HTTPS repository into a disposable private bare Git directory. No branch, worktree or Git configuration of the managed checkout is updated; there is no remote mutation. The process uses the existing GitHub CLI login as a Git credential helper, with interactive prompting disabled. Never configure broad or write-capable credentials for the worker.

No shallow or partial history is requested; PR analysis needs the actual merge base. The adapter rechecks freshness after preparation and before invoking the model. It never automatically falls back to a different commit or retries a failed acquisition. A state-volume storage preflight precedes acquisition and remote reads time out, but a full reachable history can be large and there is no hard byte/disk cap. Evaluate repository size and host storage before enabling; keep it off for unsuitable repositories and prepare revisions manually. Normal completion deletes the disposable private repository; a crash may leave it behind. No private source is added to the public platform repository.

This capability has been tested against local Git fixtures and mocked command execution, not live GitHub authentication or a real private target. See the [Git fetch documentation](https://git-scm.com/docs/git-fetch) and [GitHub CLI credential helper documentation](https://cli.github.com/manual/gh_auth_setup-git).

## Explicitly opt in to live analysis

Use a dedicated OS account or isolated machine with **no privileged repository credentials, signing assets, employer information, or production secrets**. Install the compatible agent CLI selected for the role and sign in with an eligible existing subscription. Codex remains the backward-compatible default; Claude Code is an opt-in restricted adapter preview. See [agent adapters](docs/agent-adapters.md). Confirm unattended use is permitted by the account's plan and existing usage allowance. KikiOps checks the login mode, filters inherited environment variables and uses read-only sandbox/no approvals. It does not request API keys, purchase credits, or switch to another authentication mode. It cannot prove plan entitlement or enforce model-side token budgets. It does not execute live model calls by default.

Check local capabilities without a model invocation:

```sh
python3 -m kikiops doctor
python3 -m kikiops doctor --check-login
# Optional, only if Claude Code is selected:
python3 -m kikiops doctor --check-claude-login
python3 -m kikiops provider-plan
```

After reviewing the threat model **and independently confirming that unattended CLI execution is covered by your existing allowance without extra charges**, set `live_analysis: true` and explicitly approve every selected provider. Legacy Codex-only configurations use `allow_existing_chatgpt_usage: true`; Claude requires its own provider policy, including disabled paid extra usage and isolated-host acknowledgment. Login mode is not proof of subscription entitlement, remaining balance or zero-cost execution. If that cannot be confirmed, keep live execution disabled. This is a local opt-in, not a guarantee of credential isolation.

```sh
python3 -m kikiops run --live
# or the interactive long-lived mode (no model calls when idle):
python3 -m kikiops run --live --watch --sync
```

The controller dispatches sequentially, continuing after independent completion/failure/owner/CI waits. Watch mode sleeps while idle; optional GitHub intake polls at a configured interval. A global pause or foreground session cap stops the session; a configured model allowance leaves eligible local work available and makes watch mode wait for capacity. The rolling 24-hour dispatch cap is persisted in SQLite and does not reset on process restart or explicit resume. It counts reserved dispatches conservatively across all configured providers, not actual tokens. A provider switch cannot reset this cap. With a standing autonomy policy, the [usage left in each plan](docs/standing-autonomy.md#usage-limits) is the working limit and this cap is the backstop. A quota/authentication/timeout failure pauses the controller without orchestration retry or fallback to a different agent. Provider-internal behavior requires real-host validation. There is no model call solely to ask whether work exists.

```sh
python3 -m kikiops pause      # stop new dispatch after the active unit
python3 -m kikiops status
python3 -m kikiops resume     # explicit operator decision
python3 -m kikiops retry 7    # retry one interrupted/blocked/failed unit if justified
python3 -m kikiops run --live
```

If a machine loses power, a recovered running task is marked interrupted; it will not be blindly replayed. Watch mode needs the host awake and connected.

## Optional macOS background service

The regular `run --live --watch --sync` command is still bounded by `max_jobs`. To keep accepting real independent work after that batch size, opt in to `background_enabled: true` **only after** verifying the dedicated account, CLI compatibility and existing allowance. The background mode has the persistent `daily_max_jobs` hard cap in place of the one-shot cap. It sleeps when idle without model calls. Reaching the configured model allowance leaves approved local validation eligible under its separate budget: a foreground run exits with `model allowance exhausted`, while an explicitly watching controller reports `budget_wait` and resumes model dispatch only as the original rolling reservations expire. Reservations are never refunded or reset. Operator pauses, recovery gates, foreground session caps and actual provider/API quota errors still stop all dispatch; existing paused controllers require explicit inspection and resume. An unavailable intake source is isolated until the next explicit session, and the controller can process other ready work. If all configured intake sources fail, the controller drains existing ready work and exits. Any recognized quota error pauses the entire controller without retry.

On the intended Mac, from the trusted source checkout and using private settings outside source:

```sh
python3 -m kikiops doctor --check-login
python3 -m kikiops service-plan
```

This writes a private, inspectable `com.kikiops.controller.plist` in the configured state directory. It does **not** install or start anything. The plan records an absolute interpreter, local source, CLI search paths, private logs and restrictive umask. It has no automatic restart, timers or recurring schedules. The owner may manually run the equivalent foreground command first:

```sh
python3 -m kikiops run --live --watch --sync --background
```

For a login-session LaunchAgent, inspect the generated plist, validate the exact local environment and manually load it only if the start is approved. With the default state path:

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/.local/state/kikiops/com.kikiops.controller.plist"
# Query actual launchd state (not inferred from the queue heartbeat):
launchctl print "gui/$(id -u)/com.kikiops.controller"
# Unload/stop:
launchctl bootout "gui/$(id -u)/com.kikiops.controller"
```

Do not run foreground and background controllers together. A cleanly stopped process is not automatically restarted. A running watcher remains alive at its configured model allowance and waits for rolling capacity. Unexpected abandoned reserved execution requires explicit recovery acknowledgment as described above. Pause from the CLI to finish the active unit before stopping; an abrupt stop may interrupt active work. After inspecting the cause and available allowance, resume manually and explicitly start a new authorized session. The dashboard and CLI report the last recorded queue state and timestamp, not proof of a live process. This plan is offline-tested; deployment on the target Mac is not yet verified.

## Local validation without GitHub Actions

Local validation plans and checks are **operator-owned**. KikiOps does not enable, trigger, rerun or change any GitHub Actions workflow. It does not fetch revisions, install dependencies, build/pull container images, publish status checks, modify branches or spend hosted CI minutes while validating. The separate opt-in draft publisher can trigger repository workflows if explicitly used; leave it disabled where hosted CI usage has not been approved.

### Plan and preview (no execution)

Create a private plan outside all source repositories:

```sh
cp examples/validation.example.json ~/.config/kikiops/validation.local.json
chmod 600 ~/.config/kikiops/validation.local.json
```

Edit the example for the allowlisted project, actual test/lint/build commands, and existing trusted local Linux image ID. List checks this plan cannot run under the optional [`known_gaps`](docs/standing-autonomy.md#checks-that-did-not-run), so reviewers are told. To run only some checks before a pull request, and all of them on the merge candidate, name them in [`quick_checks`](docs/standing-autonomy.md#quick-checks-before-the-pull-request). Example commands are illustrative, not a claim that they cover your project. Set `BASE_SHA` and `CANDIDATE_SHA` to the full, already-present local Git commit IDs. Preview the default full plan:

```sh
python3 -m kikiops validate-local example \
  --plan ~/.config/kikiops/validation.local.json \
  --candidate "$CANDIDATE_SHA" --base "$BASE_SHA"
```

Preview does not contact a container engine or start a process from repository code. Exact ancestry is checked locally; a nonancestor base is not treated as included. The default is the entire configured suite. With `--targeted`, every changed path must be covered by an explicit owner-defined exact path or directory prefix and at least one core check always runs. Unclassified paths, shared paths declared in `full_paths`, common sensitive build/config/lock files, missing ancestry and an empty change set force a full plan. This is conservative selection guidance, not a complete dependency analysis. Full validation is required when impact or coverage is uncertain.

### Explicit execution on an approved local host

KikiOps supports an **already installed rootless Linux Docker engine with a real local Unix socket**, systemd-delegated cgroup v2, and seccomp and an owner-approved, locally present Linux container image specified by immutable `sha256:…` image ID, not a mutable tag. Dependencies, tools, `/bin/sh` and GNU-compatible `/bin/tar` must already be available inside that image. The engine must report memory, swap, process and CPU quota/period enforcement; those capabilities and security options are part of the evidence fingerprint. Images declaring volumes are refused. Do not purchase services or pull/build images through KikiOps. Do not use a forwarded socket, remote daemon, shared/privileged account, image with embedded credentials, or a host with production access. Verify that the engine, image licensing, OS isolation, file sharing and resource use fit your existing environment; a container is not a complete security boundary.

The runner:

- Reads exact local committed regular blobs (including files that Git archive export filters would omit), checks their IDs, refuses symlinks/submodules, and enforces snapshot size/file-count limits. No managed clone modification or lazy remote fetch.
- Uses a fresh container per check, with a bounded private archive transferred through stdin into a writable tmpfs workspace, no network, no host credentials/state mounts or Docker socket, non-root user, no Linux capabilities, no new privileges, read-only root filesystem, disabled image health checks, no image pull, and explicit CPU, memory, process and wall-time limits. Before extraction, the runner verifies the actual container CPU, memory, swap and process limits. The archive accepts only private regular files/directories, preserves executable intent, strips host ownership/metadata, and checks storage including tar headers and padding. No host source directory is mounted. Checks run only after extraction succeeds, with stdin closed. The command is a private owner-defined argument list, never inferred from model output or repository instructions.
- Runs one check at a time per state directory. It records only local evidence, preserves a bounded private output tail and stops on unconfirmed container cleanup. There is no direct-host or paid-service fallback.

See [Docker run options](https://docs.docker.com/reference/cli/docker/container/run/) and [none network driver](https://docs.docker.com/engine/network/drivers/none/). Synthetic acceptance on an isolated ARM64 Linux VM exercised private transfer, effective limits, denied network/root writes/socket access, extraction refusal, timeout cleanup, exact-candidate cache reuse and controller-crash recovery. Repeat these checks on the actual intended host/image; this does not certify every engine or provider. Linux containers do not produce an approved signed iOS archive or prove real-device compatibility.

Both writable mounts explicitly default to `noexec`. Some suites execute generated test programs or native extensions from the workspace. An operator may separately approve `workspace_exec: true` in the private validation plan for that specific suite and immutable image. This changes a real execution restriction and must not be enabled merely to bypass a failing test. The default and omitted value remain false; `/tmp` always remains `noexec`. Opt-in execution is limited to the bounded `/workspace` tmpfs, with private `TMPDIR=/workspace/.kikiops-test-tmp`; a source collision with that reserved directory fails closed. All network, non-root, capabilities, seccomp, read-only root, resource, transport and cleanup controls remain in force. Before extracting source, the runner verifies effective writable-mount flags and rejects missing, duplicate or mismatched mounts. The policy is bound into the plan and environment fingerprints, so changing it invalidates cached evidence. Repeat real-engine acceptance for the approved policy before using it on a project. Loading an older plan now canonicalizes the omitted flag to false, changing its digest. Renew old queued validation approvals and integration-policy bindings; their previous receipts cannot authorize this upgraded executor.

For checks that need tracked paths, modes or ignore behavior, the private plan can opt in to `git_index: true`. The controller transports a bounded manifest from the exact candidate tree, rechecks every source file's bytes and executable mode, and builds a fresh index inside the disposable workspace using the image's `/usr/bin/git`. No host Git configuration, hooks, remotes, object history or credentials are copied. Source `.git` paths remain prohibited; `.kikiops-index` is reserved for controller input. The reconstructed tree must match before a check runs. The repository has an index-only marker and no HEAD commit: it cannot satisfy a history scan. A history gate must verify the exact commit and complete reachable objects independently; checking only that a repository is non-shallow is insufficient. Local comparison-history validation now rejects missing reachable commits, trees or blobs and unsupported graft, alternate or promisor storage. It never fetches missing objects during inspection.

Checks that additionally require `git rev-parse HEAD` may explicitly opt in to `git_commit: true` alongside `git_index: true`. This transfers only the exact candidate commit object, capped at 64 KiB and credential-screened, with its ID and tree checked before execution. The disposable repository has a detached HEAD and is explicitly shallow; the index-only marker remains. Commit metadata is not complete history or a complete object database: history scans and reads of Git blobs still require independent complete-history evidence. The reserved `.kikiops-commit` payload is removed before checks, counts toward snapshot/storage limits, and never imports host configuration. Enabling this option changes plan/environment fingerprints; omitted and false values preserve existing receipts.

Checks that must read complete history, such as a history secret scan, may additionally opt in to `git_history` alongside both options above, with three explicit limits: `{"max_objects": 100000, "max_pack_mb": 2048, "max_unpacked_mb": 3072}`. The controller inventories every object reachable from the exact candidate, refuses shallow, grafted, borrowed, partial-clone, index-only or missing history, checks storage, and writes one private pack containing only those objects. Unrelated branches, remotes, hooks, configuration and reflogs are never included. The executor rechecks the pack's size, object count and SHA-256 while transferring it. Inside the workspace a strict Git import must reproduce the pack identity, candidate, tree and exact reachable object count before the check starts; an import that fails is reported as `blocked`, and one that outlasts the check's time limit as `timeout`; neither is a check result. If the controller itself refuses the history (over a limit, incomplete, or not enough storage), the run stops with an error and writes no receipt. Only this mode omits the index-only and shallow markers.

`max_snapshot_mb` plus `max_pack_mb` must stay below `workspace_mb`, because source and history share the bounded workspace. While transferring, the state volume temporarily holds the source, the pack and an archive of both. Import time counts toward each check's `timeout_seconds`. The strict import also refuses malformed objects that some old repositories contain; a candidate whose history includes one cannot use this option. A clean `git fsck --strict` beforehand rules that out, though a failure may come from objects outside the candidate's history. Except for the candidate commit object, history is **not** credential-screened before transfer: old secrets are what the scan looks for. Use only redacting scanners, since a bounded output tail is stored in the private receipt. Receipts record the object count, sizes and digests. Omitting the option preserves existing plan and receipt identities.

If a controller dies during history preparation, or cannot confirm that its Git process stopped, `validation/active.json` names `history-preparation` instead of a container. Confirm that no Git process from that run remains before removing the marker. After that, the next explicit execution of a `git_history` plan deletes history workspaces abandoned by a killed run. It removes only directories carrying the claim file written when they were created; receipts, markers, renamed or copied directories and anything else are left alone. Plans without `git_history` never delete anything, and leftovers from them still need manual removal.

The index policy defaults to false and participates in the plan/environment fingerprints. This transport upgrade invalidates older validation receipts and queued plan approvals, including plans that omit the new flag. Renew explicit plan and integration-policy bindings after independent review; do not relabel old passes as evidence for the upgraded runner.

After verifying the isolated host, trusted image and explicit command list, set both `enabled` and `isolated_host_acknowledged` to true in the private plan. Explicitly authorize a local run:

```sh
python3 -m kikiops validate-local example \
  --plan ~/.config/kikiops/validation.local.json \
  --candidate "$CANDIDATE_SHA" --base "$BASE_SHA" --execute
```

### Reuse exact passing evidence

Successful checks are cached only for the same project/checkout, candidate and supplied base, validation-plan digest, validator version, local engine/image identity and operator environment epoch, within the configured cache window. The immutable image pins the installed toolchain. Change `environment_epoch` when unmeasured host conditions or inputs change; do not regard the cache as hermetic or cryptographically attested. No cross-commit reuse based solely on a similar diff. A later full run reuses identical applicable passes from a targeted run, and runs only the missing checks. Failed or interrupted checks are not silently retried. Use `--retry-failed` with `--execute` only after investigating the failure. A cache hit does not start a check.

Inspect current exact cached evidence without starting any checks:

```sh
python3 -m kikiops validate-local example \
  --plan ~/.config/kikiops/validation.local.json \
  --candidate "$CANDIDATE_SHA" --base "$BASE_SHA" --evidence-only
```

This checks local engine/image identity and receipts, but never pulls an image or starts a test container. The report distinguishes `planned`, `targeted_passed`, `full_passed`, and `incomplete`. Full means that all **configured** checks passed, not all possible release checks. It also records whether the tested candidate contains the supplied base. Neither status is a remote check or a verified current-main merge decision; `merge_authorized` and `github_checks_verified` remain false. If remote required checks exist, KikiOps must not bypass them.

All receipts, bounded output tails, and temporary files live in the private state `validation/` directory. An ordinary stop (Ctrl-C or SIGTERM) leaves nothing to clear once the container is confirmed gone. If the controller is killed or cleanup is unconfirmed, `validation/active.json` names the unique local container. With [`parallel`](docs/standing-autonomy.md#checks-side-by-side) each further container has its own `validation/active-N.json`. Any subsequent execution is refused regardless of candidate or retry flag while one of these files exists. Inspect every named container on the approved local engine, stop/remove **only those containers** if they remain, verify no work is running, and manually remove the private markers before explicitly resuming. Do not delete it simply to clear the queue. An interrupted check still needs a deliberate retry. A host crash may leave private temporary files. No raw command output is published or transmitted to a model by this adapter.

### Queue owner-approved local validation work

By default local execution remains operator-only, directly via `validate-local --execute`. To integrate explicitly approved work with the controller, set a project's `validation_plan` to the name of a private JSON plan beside the private controller config (for example, `validation.local.json`). Do not place plans in any managed checkout. The global `local_validation_queue_enabled` is false by default; set it true only on the verified isolated host. Set `daily_max_local_jobs` to a small rolling 24-hour reservation budget (default 2). Both the plan and controller configuration must be operator-controlled and private; if the plan or repository/checkout binding changes, queued approvals fail closed. Stop/pause a running controller before changing configuration; config is read when a session starts.

Preview the exact candidate with the named plan using `validate-local` (without execution). Review the planned checks, candidate/base and `plan_digest`. Explicitly approve the exact job:

```sh
python3 -m kikiops queue-validation example \
  --candidate "$CANDIDATE_SHA" --base "$BASE_SHA" \
  --approve-plan-digest "$REVIEWED_PLAN_DIGEST"
```

This pins candidate, base, project/repository/checkout, selection mode and plan digest in the durable private queue. It does not start tests, acquire remote source or call a model. An identical approved job is deduplicated. Jobs are never manufactured from PR text, model output, a repository's build configuration or an issue label. A project may specify a plan for **evidence-only** review lookup while queued execution stays disabled.

To process approved local jobs without any model calls or GitHub intake:

```sh
python3 -m kikiops run-validation-queue --execute
```

An explicitly enabled ordinary `run --live` or background controller also dispatches such jobs sequentially alongside independent review/analysis tasks. Local jobs reserve separate durable local dispatch units, not model usage. If the local budget is exhausted, other eligible analysis tasks continue; the local queue remains pending. A configured model allowance leaves approved local jobs eligible; an operator/recovery pause or actual provider/API quota error still stops the entire mixed controller. The local budget counts queued dispatch reservations (including cache hits and failed prerequisites), not actual CPU or tokens. Direct operator `validate-local --execute` is separate from queue reservations. No additional service, schedule or second concurrent controller is created. Unconfirmed container cleanup remains a hard execution blocker. An explicitly retried incomplete job may retry previous failed checks only after inspecting the cause/cleanup; it never silently retries a failed check.

An operator may add `--review-task TASK_ID` to link an existing exact PR review. A ready/running review can see the local evidence when dispatched. If the exact linked review is waiting for CI, a full configured local pass on a head containing the supplied base may wake that task **once** for independent reconsideration. The previous review is archived in the private database. A targeted pass, missing evidence, superseded review, high-risk review or waiting-owner decision never wakes such a task. The reviewer still checks fresh PR evidence and the actual required remote checks; a wake is not automatic approval, a merge or a waiver of CI. No extra model calls are manufactured simply to poll for local evidence.

When the PR reviewer is configured with a private plan, it looks up matching existing full-plan receipts at dispatch without executing any test. Only bounded check names/statuses, receipt digests/timestamps and exact candidate/base/plan identity enter the reviewer prompt; never the private output tail, plan argv or plan file path. Missing/stale/unavailable evidence is distinguished from a pass. No test script is run merely because a model asks for it. The dashboard and status command show model and local dispatch reservations separately.

### Independent PR evidence handoff

When a project has explicitly allowlisted GitHub read access, the independent reviewer can inspect existing full local evidence against a fresh PR without executing another check:

```sh
python3 -m kikiops review-evidence example 12 \
  --plan ~/.config/kikiops/validation.local.json
```

The command only reads the named PR and target ref, looks up already recorded exact head/base/full-plan receipts using the current approved local environment, then rereads the PR and target ref. No test container is started, no remote source is fetched, no model is invoked, and no PR/comment/status/workflow is changed. Changed PR/head/base/status evidence invalidates the handoff. A missing engine, unavailable local objects or missing receipts are reported as unavailable/incomplete, not successful.

It reports the observed PR state, draft/mergeability/review metadata, check-rollup counts (including pending, failed, cancelled, skipped, neutral and unknown), local evidence currency, and whether the tested head contains the observed current base. It does not certify the actual required checks, an exact GitHub test merge commit, author provenance, behavioral equivalence, release readiness or reviewer/owner authorization. Even a local full pass and a clean reported merge state never authorize a merge. Exit zero means current full local evidence exists for a head containing the observed base, **not** that the PR is mergeable or approved. The command is a read-only handoff for an independent reviewer; no remote approval or merge is implemented.

See [GitHub's required status check guidance](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks) for why reported rollups and previous passes must not be treated as verification of the actual required checks.

### Explicit read-only remote check-policy inspection

The independent reviewer may also inspect actual named check requirements without triggering, rerunning, or changing a hosted workflow:

```sh
python3 -m kikiops remote-check-evidence example 12
```

This is an explicitly requested, bounded read-only operation, not a background poll. It reads fresh PR/target metadata, active effective branch rules, and (where the branch reports protection) classic required-status-check settings. Incomplete policy permissions, ambiguous source bindings, unavailable data or unfamiliar/additional validation rules remain unverified; a denied or missing classic protection endpoint is not proof that checks are optional. It never asks for expanded permissions. An unprotected-reported branch with no observed effective named requirements is reported as `no_requirements_observed`, not an invented authorization.

For the default merge-candidate diagnostic, the PR must expose a potential merge commit and the remote commit must have the exact observed base and head as parents. If that candidate is unavailable, do not silently substitute a head. The explicit `--candidate head` option inspects head status only and cannot certify a merge candidate.

For observed requirements, the adapter reads exact-SHA check runs and commit statuses (bounded to 100 of each, never silently truncates). It matches required contexts and pinned GitHub App identities; a commit status cannot prove its pinned app identity from this API. When a named check and status both apply, both must be passing. Missing, pending, failed, cancelled, skipped, neutral or ambiguous results do not count as passing without independent applicability evidence. A changed PR, target, policy or check observation invalidates a positive handoff. Incomplete policy is reported promptly without repeating a denied request.

The output distinguishes `observed_named_checks_passed`, `non_passing_or_unverified`, `no_requirements_observed` and uncertainty. Exit zero reflects only observed named-check evidence on the inspected exact test-merge parents, not general permission to merge. The adapter does not establish full workflow/job/path applicability, review approvals, author identity, actual final merge method, rollout compatibility, owner decisions or release evidence. It does not inspect secrets or modify repository permissions/settings. **It always reports merge authorization false.** Head diagnostics and unavailable/incomplete evidence return nonzero.

### Independent merge-readiness evidence (read-only)

For an explicit independent review, copy `examples/merge-policy.example.json` to a **private, mode 0600** file outside all managed checkouts, KikiOps source and runtime state. Replace the synthetic repository and account IDs with actual GitHub numeric IDs verified by the operator. The author and trusted reviewer allowlists must be disjoint; a role name, display name, branch name or model report is not account provenance.

```sh
cp examples/merge-policy.example.json ~/.config/kikiops/merge-policy.local.json
chmod 600 ~/.config/kikiops/merge-policy.local.json
# Edit the private policy and use the same approved local validation plan.
python3 -m kikiops merge-readiness example 12 \
  --ticket 1 --revision 2 \
  --plan ~/.config/kikiops/validation.local.json \
  --policy ~/.config/kikiops/merge-policy.local.json
```

Reserve the PR through `merge-train` first and supply its exact ticket and revision. This command reads remote metadata and existing receipts and records a bounded advisory result in private SQLite state; it does not execute tests, fetch source, invoke a model, approve a PR, or trigger GitHub Actions. First validate the exact locally available **synthetic test merge commit** against the observed base with the full approved local plan. A head-only or targeted pass is insufficient. Head, base and candidate must match before and after assessment, and an intervening reservation revision or release rejects the result. Unrelated ready tasks remain claimable while assessment runs. `merge-train example evidence 1` reads at most 20 historical records; it never certifies current remote state or revives old evidence after a rebind.

The gate checks exact repository identity, same-repository PR provenance, merge-commit method availability, current full-plan candidate evidence, the latest substantive GitHub review decisions and a current exact-head approval from an allowlisted non-author account. It rejects unresolved changes requests, incomplete review history (including a full 100-entry page), unknown/nonpassing check evidence, stale or inconsistent revisions, and expired receipts. It rechecks identities and PR state after remote policy inspection. See [GitHub's review API](https://docs.github.com/en/rest/pulls/reviews#list-reviews-for-a-pull-request) for chronological review history.

Exit zero means `manual_review_required`: machine evidence is present, **not** permission to merge. The report digest correlates that observed evidence, not a signature or reusable approval token. GitHub account IDs do not establish separate credential control or substantive independent source review. Verify those manually along with owner authority, risk, behavior equivalence, all applicable jobs and remaining repository rules, skipped/neutral applicability, and fresh exact base/head/candidate immediately before any independently authorized merge. This schema-1 diagnostic does not execute merges. Squash/rebase, fork authoring and pagination beyond the first review page are unsupported. The separately configured solo-owner mode is described above. Do not share the private report or real account IDs in a public repository.


Public API reference: [effective branch rules](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch), [classic required status checks](https://docs.github.com/en/rest/branches/branch-protection#get-status-checks-protection), [check runs](https://docs.github.com/en/rest/checks/runs#list-check-runs-for-a-git-reference), [combined commit status](https://docs.github.com/en/rest/commits/statuses#get-the-combined-status-for-a-specific-reference). The adapter is tested with mocked read responses only; actual private-repository permissions and policy coverage must be independently validated.

## Scoped patch proposals (opt-in)

With existing-allowance authorization and an isolated host, enable `live_proposals: true` as well. The controller reads an exact committed local base and prompts the read-only model for structured, full-file replacements. A trusted local validator checks allowlisted existing text paths, matching original digests, patch size and clean application in a disposable directory.

```sh
python3 -m kikiops propose example maintenance "Simplify equivalent helper" --file src/helper.py
python3 -m kikiops run --live
python3 -m kikiops status
python3 -m kikiops patch 1
```

The controller persists an exact SHA-256-addressed patch outside the project, marks author work waiting for the owner, and atomically adds a separate reviewer task. It checks stale local base and tampering at review time. This is logical reviewer separation, **not separate authentication or independent merge authority**. No proposed code is executed, no tests are claimed, and no branch, PR or remote write occurs. The patch command displays the verified patch; it does not apply it. File path exclusions are conservative, not a secret detector or complete security policy.

## Private correction candidates

After an evidence-backed defect proposal has a separate, completed LOW-risk
review without findings, prepare exact regression-only and corrected sibling
commits in private state. Both have the approved base as their parent and carry
identical regression-test bytes. The managed checkout is preserved, including
uncommitted work.

```sh
python3 -m kikiops prepare-correction example 12 --regression-file tests/test_value.py
python3 -m kikiops prepare-correction example 12 --regression-file tests/test_value.py \
  --execute --approve-digest EXACT_PLAN_SHA256
```

The preview binds author/reviewer executions, current base, exact patch,
regression paths and complete reachable-object inventory. Execution requires the
same current digest and checks destination capacity before writing an intent.
The explicit `--max-object-mb` bound defaults to 1024 MiB and may be set up to
3072 MiB; the 200,000-object limit also applies. Partial, shallow, borrowed or
corrupt history is refused. Preparation creates an isolated, verified object
store without source configuration, hooks, remotes, alternates or hardlinks.
When using a thin VM disk, separately verify capacity and reserve on its host.

Completed preparation is verified before reuse. An interrupted preparation stays
blocked for inspection and never retries automatically. This command executes
no proposed code and grants no publication authority. Running the regression
against both candidates, inspecting the actual failure, completing the full
corrected-candidate validation and reviewing final integration remain required.

Queue the prepared candidates through the existing per-project private validation
plan and local allowance. First preview each variant, then approve its exact plan
digest. Repeat with `--variant correction` for full corrected-candidate checks.

```sh
python3 -m kikiops correction-validation-plan example 12 --regression-file tests/test_value.py \
  --preparation-digest EXACT_PREPARATION_SHA256 --variant regression
python3 -m kikiops queue-correction-validation example 12 --regression-file tests/test_value.py \
  --preparation-digest EXACT_PREPARATION_SHA256 --variant regression --approve-plan-digest EXACT_PLAN_SHA256
python3 -m kikiops run-validation-queue --execute
```

Regression checks use conservative targeted selection; the corrected candidate
always uses the full configured plan. Admission and dispatch revalidate the exact
prepared store, original project binding, author/reviewer evidence, base, scope
and private plan. Neither can create missing candidates or redirect validation to
an arbitrary checkout. Queue state and local usage survive restart, while model
reservations are unchanged. A failed check is evidence to inspect, not proof that
the intended assertion failed; independent review of the actual failure and final
integration evidence is still required.

## Owner-gated draft publisher (disabled by default)

Only for explicitly approved, private repositories. A separate reviewer task must complete with a LOW risk recommendation, and the author remains waiting for owner. The plan is generated locally, expires within 24 hours, and contains an exact patch. It is private source material.

```sh
python3 -m kikiops draft-plan 1
```

Inspect the patch and complete review; check the applicable Actions workflows and confirm that creating a branch and draft fits your existing allowance. **Do not enable live publishing when this is unknown.** Use a separate restricted OS account with a repository-scoped GitHub CLI credential. Create its private config from `examples/publisher.example.json`, explicitly allowlist the exact private repository name and stable numeric ID, and set `enabled: true` only after validating the environment. The operator transfers the exact private bundle locally; never upload it to the public project. Use `chmod 600` on the config and bundle, and `0700` on publisher state.

The command below is an owner-only step, not an agent workflow. It can create a branch/draft and therefore trigger applicable CI; do not run it without confirming those costs are covered.

```sh
python3 -m kikiops publish-draft /private/path/bundle.json \
  --publisher-config /private/path/publisher.json \
  --approve-digest EXACT_PLAN_SHA256 --acknowledge-ci-cost
```

For a repository where hosted CI is prohibited, prepare the alternative plan with
`draft-plan 1 --no-hosted-ci`. It binds the exact workflow tree into the approved
bundle. In the separate private publisher config, add a `no_hosted_ci_workflows`
entry for the same repository with `workflow_tree_digest` from that plan and
`publication_events: "push_pull_request_only"`. This is an operator attestation:
review the actual workflows and integrations first; a digest alone does not
establish their behavior. Only enroll when every workflow that branch or PR
creation can trigger is covered by GitHub's supported skip instructions.
Manual-only and reusable workflows do not create publication triggers by
themselves. Unknown or unsupported triggers, such as `pull_request_target` or
`create`, must remain unenrolled.

Then use `publish-draft ... --approve-digest EXACT_PLAN_SHA256 --no-hosted-ci`
instead of acknowledging CI cost. The publisher requires matching policy and
bundle digests, the reviewed default branch as target, and an unchanged remote
workflow tree. It verifies the commit's `[skip ci]` message before creating a
branch. Base/default-branch changes stop subsequent writes. The spending mode
cannot change during recovery. This does not disable workflows, dispatch jobs,
alter rules, fabricate checks or permit merging past required checks. Skipped
required checks can remain pending and block integration. See GitHub's
[skip-instruction limits](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs).
The mode remains an owner-gated draft operation; defect publication and the
full autonomous correction loop are still outside this adapter.

Publication records a durable branch claim and each send intent before a GitHub write. Repeating the same approved operation first reconciles attempted steps with exact read requests; it never repeats an uncertain POST. A known tree or commit must verify, and an uncertain branch or PR must resolve to one exact identity. Missing tree/commit identities, foreign branches, ambiguous results and old journal formats remain blocked for private inspection. A refreshed approval cannot take over an unresolved branch claim.

The original completed receipt survives restart. An expired approval permits only read-only reconciliation of an existing exact claim and replay of its local receipt; starting an operation or sending any new write still requires an unexpired approval. Keep the original bundle and private publisher state for recovery. Do not delete a journal to force a retry.

A draft is not merge permission. This adapter has offline simulation coverage only; no external writes or CI were performed during tests.

## Public-source protection

The public source manifest, secret-pattern checker and optional staged-file hook add defense in depth. Read [docs/publication-safety.md](docs/publication-safety.md). Run `python3 scripts/check_public.py --worktree` before public/API publication. To enable the local Git hook: `git config core.hooksPath .githooks`. No company-specific skills or personal data should ever appear in the public repository.

## Generic skills only

Original framework-independent skills ship in `kikiops/skills/`: independent PR risk review, correctness/regression audit, measured performance bottleneck audit, behavior-preserving code maintenance, and reachable weakness audit. Stable role IDs remain reviewer, correctness, performance, and maintenance, plus security for a project that lists it. Maintenance also includes authorized dependency assessment; manifest/lockfile edits remain outside the scoped patch adapter. Each playbook includes scope, investigation steps, evidence requirements, stop conditions, and public references. KikiOps does not search ChatGPT, employer repositories, home folders, or other skill installations for existing skills. Never add company-specific, proprietary, confidential or employer-derived skills, instructions, code, sample data or policies.

An operator may add original, generic Markdown instructions explicitly to the local configuration directory's `skills/` folder. Example:

```json
{
  "generic_skills_reviewed": true,
  "include_generic_skills": {
    "reviewer": "generic-test-strategy.md"
  }
}
```

The file is intentionally not shipped, auto-synced, or stored in a public repo. Only named `.md` files, under the designated directory and outside managed projects and source, can be included. The operator must review provenance and contents; software cannot reliably determine whether prose contains proprietary knowledge. Extensions supplement rather than replace the built-in safety limits.

## State and boundaries

| Component | Location |
|---|---|
| Public source | This project |
| Private runtime config | `~/.config/kikiops/config.json` |
| Queue and audit history | `~/.local/state/kikiops/queue.sqlite` (private directory) |
| Optional service plan and logs | Private state directory; never committed |
| Local validation and merge policy plans | Private owner configuration directory; never committed |
| Local validation receipts, cleanup marker and outputs | Private state `validation/` directory; never committed |
| Demo queue | `~/.local/state/kikiops-demo/` |
| Model snapshots and optional revision storage | Private disposable Git objects and verified regular-blob snapshots; cleaned on normal exit |
| Dashboard | Loopback, read-only, no external assets |

Read [docs/architecture.md](docs/architecture.md) and [SECURITY.md](SECURITY.md) before using any private repository. The local dashboard requires an ephemeral token generated at startup, stays loopback-only, and exposes only queue metadata and event kinds. Raw payloads, reports, event messages and pause reasons are not served. Inspect a stored report privately with `python3 -m kikiops report TASK_ID` (use the same private config). Do not run the dashboard in redirected or shared terminals, or expose it through tunnels. Lock clears the browser view, not the server token; stop the dashboard to revoke it. Logs/results may contain private code context: never publish state, config or reports. See [local host security](docs/local-host-security.md) before enabling live work.

## Roadmap

1. **Current:** durable queue, read-only PR and opted-in issue intake, generic skills, local dashboard, per-project/per-role agent adapters (Codex and offline-tested Claude preview), explicit allowance controls, optional exact-revision preparation, background mode/Mac service plan, bounded patch proposals, local reviewer handoffs, operator-owned queued local validation, separate reservation limits, evidence reuse exact-PR reviewer handoffs, explicit remote named-check policy inspection, read-only exact-candidate/account review evidence, and an explicit owner-gated draft publisher (offline-tested only).
2. **Next:** validate real CLI on an isolated entitled host, real-host container/revision/credential and remote policy validation; independently verify actual workflow/job/path and owner authorization evidence without triggering hosted jobs and validate the draft publisher on a disposable private target only when CI costs and credential isolation are approved.
3. **Later:** independently verified credential separation, live acceptance of the optional isolated merge broker, an autonomous audit-to-patch publication loop, complete project/platform validation, feedback and release evidence. Until these are implemented and verified there is no autonomous code editing, PR creation, merge, deploy or release authorization.

No subscription upgrades, paid cloud services, or CI reruns are required for the demo.

## Repeatable local verification (no GitHub Actions)

From the trusted source checkout, with Python 3.12 or newer already installed:

```sh
python3 scripts/verify_local.py
python3 scripts/verify_local.py --wheel
```

The first command runs the public-file guard, local tests, CLI smoke and optional installed Node.js dashboard syntax check. The second also builds a wheel from **only** manifest-listed public files, installs it into a temporary directory and runs the disposable pilot from that installed wheel outside the source checkout, using already-installed pip/setuptools/wheel with `--no-index --no-deps --no-build-isolation`. If tooling is missing, it fails rather than downloading or installing tools; the regular source verification remains available. All staging and test data are temporary; no service, model login, agent invocation, GitHub Actions, production data or deployment is involved. The verifier filters inherited environment variables, but is not a sandbox; run only trusted source in a restricted account. Optional GnuPG tests report skips if GnuPG is unavailable. A passing local suite is not live-provider, real-account, target-OS or release certification. Linux verification was exercised; run the same command on the intended macOS host before relying on it. Native Windows execution is not certified.

## Controlled integration pilot

### Offline simulation (no model calls)

Run from source or an installed package:

```sh
python3 -m kikiops pilot
```

This creates a disposable real Git repository and queue, reproduces a synthetic defect and tests its proposed correction in an isolated snapshot, checks exact patch review handoffs and a local dependency candidate, and verifies that waiting work does not stop unrelated tasks. Both provider routes are exercised with deterministic injected responses, **not live Codex or Claude**. The pilot also verifies integration priority, durable reservations, simulated remote base drift and explicit continuation. No network, hosted CI, repository publication, package manager, or real project state is used. Temporary data is removed on exit.

### Explicit host trial

To prepare a separate, persistent Mac host pilot, choose a new directory outside every checkout:

```sh
python3 -m kikiops pilot --prepare "$HOME/kikiops-host-pilot" --provider codex
python3 -m kikiops --config "$HOME/kikiops-host-pilot/pilot-config.json" provider-plan
python3 -m kikiops --config "$HOME/kikiops-host-pilot/pilot-config.json" status
python3 -m kikiops --config "$HOME/kikiops-host-pilot/pilot-config.json" host-check --state "$HOME/kikiops-host-pilot/state" --check-filevault
```

The generated configuration is disabled, contains only a local synthetic repo with no remote, and queues two read-only tasks. Preparation records the provider and fixture revision privately; a prior preparation lacking that binding must be recreated in a new directory. Use `--provider claude` for a Claude-only existing subscription or `--provider mixed` (the original default) only if both are independently eligible. It cannot run models as generated. Do not invoke the live pilot until the intended provider is installed, signed in under an existing eligible subscription, paid overage and credit purchases are disabled independently, and the host isolation requirements are satisfied. See the [local host security](docs/local-host-security.md) guidance. Verify login using `doctor --check-login` and/or `doctor --check-claude-login` for the selected provider; login is not billing verification.

After personally verifying those three prerequisites on the intended isolated account, explicitly run the synthetic pilot once (the on-disk configuration remains disabled):

```sh
python3 -m kikiops pilot --run-prepared "$HOME/kikiops-host-pilot" --provider codex \
  --acknowledge-existing-subscription \
  --acknowledge-no-paid-overage \
  --acknowledge-isolated-host
```

This command requires the explicit provider to match the private preparation-time provider/fixture binding and generated configuration, checks the exact built-in committed fixture and two untouched queue tasks, and constructs only an in-memory live configuration for the two bounded tasks. No live project, GitHub intake, proposals, watch mode, service, deployment or remote write is enabled. It reserves a one-shot attempt before dispatch and refuses replay even after a failure or interruption; inspect the reports and account usage before deciding on any new pilot. A provider quota/auth failure stops the batch. The receipt reports dispatch reservations, valid structured reports and provider route, not actual billed calls, cost or independent reviewer identity. The offline tests inject provider responses; only execution on the intended host exercises real CLI login and transport. Review private reports with the generated **disabled** config and CLI `report` command. Successful synthetic execution is not independent reviewer authentication, entitlement proof, credential isolation certification or release readiness.
