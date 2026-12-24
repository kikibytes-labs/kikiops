# KikiOps

Local-first software engineering orchestration with a durable, priority-ordered work queue.

KikiOps is a **0.1.0 read-only orchestration prototype**, not an autonomous production merge service. It keeps independent work moving after an agent finishes or a task blocks. It does not manufacture tasks, rerun CI, or try to circumvent model usage limits.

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

Edit the config to point to an explicitly allowlisted local Git repository (any language/framework). Set `repository` to `owner/repo` only if you want GitHub read-only intake. Projects may use different base branches and roles. Keep `live_analysis: false` until reviewing the security notes below.

```sh
python3 -m kikiops add example correctness "Investigate recovery invariant" --priority P1
python3 -m kikiops status
python3 -m kikiops dashboard
```

The queue deduplicates manually submitted work by project/role/committed SHA/title. For GitHub intake, install and authenticate the GitHub CLI with **read-only repository access**. Then use:

```sh
python3 -m kikiops sync
```

Intake fingerprints PR number, exact head/base, author, draft and merge state, and check rollup. It supersedes obsolete pending reviews. This is not verification of actual required jobs or mergeability; there are no GitHub mutation paths. Fetch required exact Git objects into the allowlisted local clone yourself before running PR analysis. Missing objects, oversized diffs or unsupported symlink snapshots cause analysis failure rather than an invented review.

## Explicitly opt in to live analysis

Use a dedicated OS account or isolated machine with **no privileged repository credentials, signing assets, employer information, or production secrets**. Install a compatible Codex CLI there and sign in with an eligible ChatGPT account. Confirm unattended use is permitted by the account's plan and existing usage allowance. KikiOps checks the login mode, filters inherited environment variables and uses read-only sandbox/no approvals. It does not request API keys, purchase credits, or switch to another authentication mode. It cannot prove plan entitlement or enforce model-side token budgets. It does not execute live model calls by default.

After reviewing the threat model, set `live_analysis: true`. This is a local opt-in, not a guarantee of credential isolation.

```sh
python3 -m kikiops run --live
# or the interactive long-lived mode (no model calls when idle):
python3 -m kikiops run --live --watch --sync
```

The controller dispatches sequentially, continuing after independent completion/failure/owner/CI waits. Watch mode sleeps while idle; optional GitHub intake polls at a configured interval. A global pause or configured cap stops the session. A quota/authentication/timeout failure pauses the controller without retry. There is no model call solely to ask whether work exists.

```sh
python3 -m kikiops pause      # stop new dispatch after the active unit
python3 -m kikiops status
python3 -m kikiops resume     # explicit operator decision
python3 -m kikiops retry 7    # retry one interrupted/blocked/failed unit if justified
python3 -m kikiops run --live
```

If a machine loses power, a recovered running task is marked interrupted; it will not be blindly replayed. Watch mode needs the host awake and connected. It is not automatically installed as a background service.

## Generic skills only

Original framework-independent skills ship in `kikiops/skills/`: reviewer, correctness, performance, maintenance. KikiOps does not search ChatGPT, employer repositories, home folders, or other skill installations for existing skills. Never add company-specific, proprietary, confidential or employer-derived skills, instructions, code, sample data or policies.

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

1. **Current:** persistent queue, priority/pause/recovery, duplicate suppression, generic skills, local dashboard, demo, opt-in analysis and GitHub read-only PR intake.
2. **Next:** verified runtime/auth test on an isolated host, reliable local revision preparation, continuous event intake, bounded discovery and scoped patch-only worker with local tests.
3. **Later:** independently authenticated write broker for draft PRs, exact-head/current-base/relevant-CI merge gates, approval and audit controls, feedback and release evidence. Until these are implemented and verified there is no autonomous code editing, PR creation, merge, deploy or release authorization.

No subscription upgrades, paid cloud services, or CI reruns are required for the demo.
