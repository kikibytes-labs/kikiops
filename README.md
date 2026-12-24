# KikiOps

Local-first software engineering orchestration with a durable, priority-ordered work queue.

KikiOps is a **0.3.0 draft-publication orchestration preview**, not an autonomous production merge service. It keeps independent work moving after an agent finishes or a task blocks. It does not manufacture tasks, rerun CI, or try to circumvent model usage limits.

## Start locally (no AI calls)

Requirements: Python 3.12+ on macOS/Linux, Git for committed source analysis. The demo has no dependencies or credentials. Run from the repository directory:

```sh
python3 -m kikiops demo --serve
```

Open http://127.0.0.1:8787. The fixture processes five tasks: one awaits CI, one awaits owner approval, and three independently complete. Re-running the fixture does not duplicate completed work. Ctrl+C stops the dashboard. Demo queue is stored separately under `~/.local/state/kikiops-demo`.

Run the tests:

```sh
python3 -m unittest discover -s tests -v
```

## Add a real repository

Create your local configuration outside the source tree:

```sh
mkdir -p ~/.config/kikiops
cp examples/config.example.json ~/.config/kikiops/config.json
chmod 600 ~/.config/kikiops/config.json
```

Edit the config to point to an explicitly allowlisted local Git repository (any language/framework). Set `repository` to `owner/repo` only if you want GitHub read-only intake. Projects may use different base branches and roles. Keep live analysis, proposal generation and allowance acknowledgment disabled until reviewing the security notes below.

```sh
python3 -m kikiops add example correctness "Investigate recovery invariant" --priority P1
python3 -m kikiops status
python3 -m kikiops dashboard
```

The queue deduplicates manually submitted work by project/role/committed SHA/title. For GitHub intake, install and authenticate the GitHub CLI with **read-only repository access**. Then use:

```sh
python3 -m kikiops sync
```

Intake fingerprints PR number, exact head/base, author, draft and merge state, and check rollup. It supersedes obsolete pending reviews. This is not verification of actual required jobs or mergeability; intake has no GitHub mutation path. Fetch required exact Git objects into the allowlisted local clone yourself before running PR analysis. Missing objects, oversized diffs or unsupported symlink snapshots cause analysis failure rather than an invented review.

## Explicitly opt in to live analysis

Use a dedicated OS account or isolated machine with **no privileged repository credentials, signing assets, employer information, or production secrets**. Install a compatible Codex CLI there and sign in with an eligible ChatGPT account. Confirm unattended use is permitted by the account's plan and existing usage allowance. KikiOps checks the login mode, filters inherited environment variables and uses read-only sandbox/no approvals. It does not request API keys, purchase credits, or switch to another authentication mode. It cannot prove plan entitlement or enforce model-side token budgets. It does not execute live model calls by default.

Check local capabilities without a model invocation:

```sh
python3 -m kikiops doctor
python3 -m kikiops doctor --check-login
```

After reviewing the threat model **and independently confirming that unattended CLI execution is covered by your existing allowance without extra charges**, set `live_analysis: true` and `allow_existing_chatgpt_usage: true`. Login mode is not proof of subscription entitlement, remaining balance or zero-cost execution. If that cannot be confirmed, keep live execution disabled. This is a local opt-in, not a guarantee of credential isolation.

```sh
python3 -m kikiops run --live
# or the interactive long-lived mode (no model calls when idle):
python3 -m kikiops run --live --watch --sync
```

The controller dispatches sequentially, continuing after independent completion/failure/owner/CI waits. Watch mode sleeps while idle; optional GitHub intake polls at a configured interval. A global pause or configured cap stops the session. The rolling 24-hour dispatch cap is persisted in SQLite and does not reset on process restart or explicit resume. It counts reserved dispatches conservatively, not actual tokens. A quota/authentication/timeout failure pauses the controller without retry. There is no model call solely to ask whether work exists.

```sh
python3 -m kikiops pause      # stop new dispatch after the active unit
python3 -m kikiops status
python3 -m kikiops resume     # explicit operator decision
python3 -m kikiops retry 7    # retry one interrupted/blocked/failed unit if justified
python3 -m kikiops run --live
```

If a machine loses power, a recovered running task is marked interrupted; it will not be blindly replayed. Watch mode needs the host awake and connected. It is not automatically installed as a background service.

## Scoped patch proposals (opt-in)

With existing-allowance authorization and an isolated host, enable `live_proposals: true` as well. The controller reads an exact committed local base and prompts the read-only model for structured, full-file replacements. A trusted local validator checks allowlisted existing text paths, matching original digests, patch size and clean application in a disposable directory.

```sh
python3 -m kikiops propose example maintenance "Simplify equivalent helper" --file src/helper.py
python3 -m kikiops run --live
python3 -m kikiops status
python3 -m kikiops patch 1
```

The controller persists an exact SHA-256-addressed patch outside the project, marks author work waiting for the owner, and atomically adds a separate reviewer task. It checks stale local base and tampering at review time. This is logical reviewer separation, **not separate authentication or independent merge authority**. No proposed code is executed, no tests are claimed, and no branch, PR or remote write occurs. The patch command displays the verified patch; it does not apply it. File path exclusions are conservative, not a secret detector or complete security policy.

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

A draft is not merge permission. This adapter has offline simulation coverage only; no external writes or CI were performed during tests.

## Public-source protection

The public source manifest, secret-pattern checker and optional staged-file hook add defense in depth. Read [docs/publication-safety.md](docs/publication-safety.md). Run `python3 scripts/check_public.py --worktree` before public/API publication. To enable the local Git hook: `git config core.hooksPath .githooks`. No company-specific skills or personal data should ever appear in the public repository.

## Generic skills only

Original framework-independent skills ship in `kikiops/skills/`: independent PR risk review, correctness/regression audit, measured performance bottleneck audit, and behavior-preserving code maintenance. Stable role IDs remain reviewer, correctness, performance, and maintenance. Each playbook includes scope, investigation steps, evidence requirements, stop conditions, and public references. KikiOps does not search ChatGPT, employer repositories, home folders, or other skill installations for existing skills. Never add company-specific, proprietary, confidential or employer-derived skills, instructions, code, sample data or policies.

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
| Queue and audit history | `~/.local/state/kikiops/queue.sqlite` |
| Demo queue | `~/.local/state/kikiops-demo/` |
| Model snapshots | Temporary Git archives, cleaned on normal exit |
| Dashboard | Loopback, read-only, no external assets |

Read [docs/architecture.md](docs/architecture.md) and [SECURITY.md](SECURITY.md) before using any private repository. The default local dashboard is not a multi-user or remotely exposed service. Logs/results may contain private code context: never publish state, config or reports.

## Roadmap

1. **Current:** durable queue, read-only intake, generic skills, local dashboard, explicit allowance controls, bounded patch proposals, automatic local reviewer handoffs, and an explicit owner-gated draft publisher (offline-tested only).
2. **Next:** validate real CLI on an isolated entitled host, reliable revision preparation, event intake and bounded discovery; add isolated regression test execution and validate the draft publisher on a disposable private target only when CI costs and credential isolation are approved.
3. **Later:** independently verified credential separation, exact-head/current-base/relevant-CI merge gates, approval and audit controls, feedback and release evidence. Until these are implemented and verified there is no autonomous code editing, PR creation, merge, deploy or release authorization.

No subscription upgrades, paid cloud services, or CI reruns are required for the demo.
