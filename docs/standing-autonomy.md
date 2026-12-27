# Standing autonomy

With this policy on, KikiOps works like a small engineering team. A discovery
agent files findings, an implementation agent fixes related ones together, and
separate reviewers send the work back or let it merge. Nobody approves each fix.

Only two kinds of finding wait for the owner:

- a change to business logic, such as rules, prices, limits or what users may do
- a change where a mistake could cause severe or irreversible harm

Paths listed in `owner_paths` also wait.

## One daily cycle

1. At `daily_start`, discovery examines the area checked longest ago. It is
   skipped when `max_waiting_findings` are already waiting.
2. The most important finding is offered to one author, together with up to three
   others that share a file or folder, within ten files. The author decides which
   belong in one change. The rest return to the queue.
3. A separate reviewer reads the patch. The new test must then fail before the
   fix and pass after it.
4. The Mac opens a draft PR that says in plain words what it fixes, and reports the
   exact merge candidate. The VM runs the full validation plan on it, and a second
   reviewer decides.
5. The Mac moves the draft to ready and merges it. It then deletes the branch, if that
   still holds exactly the published commit.

The search looks for one category in one area: `correctness`, `performance`,
`maintenance` or `security`. A project uses only the `roles` it lists, and `security`
only if it is listed by name. The owner can choose the next search in the dashboard.
Open findings still come first, and a search that newer code overtook is not used up.

A `security` finding needs a concrete path in the code from what an attacker controls to
the harm. Agents never contact a live system or write an attack. The proof is a failing
test, as for any fix. A secret is reported by its place only and waits for the owner,
because a person has to replace it. If an agent quotes one anyway in a form that KikiOps
recognises, such as a known key format, none of its text is stored. Other forms, such as
a short password in a sentence, are not recognised, so this is a safety net and not a
guarantee. Security fixes are never combined with others. Their
agents are told to say in the pull request and the log which rule was missing, not how
to use the gap. That is an instruction to the agents and the reviewers, not a filter.
Files that KikiOps may never change, such as those with `password` or `token` in their
name, stay off limits. A weakness there waits for the owner with only the file's name, and
so does one without a test file that a fix could extend. These cannot be approved: the
owner fixes them and chooses **I will handle it**, or asks for another recommendation
with a note. No security finding is set aside silently. Other categories still set aside
what KikiOps may not change or what is not proven.

**A security fix shows the weakness.** The draft pull request and its test are readable by
everyone who can read the repository, from the moment the draft opens. The weakness stays
usable until the fix is merged and deployed, and KikiOps does not deploy. A severe one
(P0), or one that touches business logic, goes to the owner first and no draft opens before the
owner approves it. Drafts that KikiOps closes, and the ones it merges, lose their branch,
but GitHub keeps showing their changes on the closed pull request.

A category that is taken out of `roles` is switched off. Its open findings stay listed,
but wait outside the line until it is listed again.

Every agent before the final review checks that the problem is real and reachable,
and that the fix agrees with the other code and docs for the same rule. They read
only what that takes, and may not state a guess as a fact. The first reviewer checks
all of this itself. The final reviewer does not repeat it. It reads the whole diff
and checks what changed since the first review, the check results and the summary
shown in the log.

The first reviewer answers with one verdict: `pass`, `send_back`,
`business_logic` or `severe_harm`. Only the last two wait for the owner. Being
unsure is a reason to send work back, not to ask.

Each step starts when the one before it finishes. Only the first has a time. A
missed start begins when the Mac next runs the command. One cycle normally uses
three or four model runs, and the rolling daily cap still applies.

To let one session go on, set `fixes_per_cycle` and `searches_per_cycle` to `0`,
which means no fixed number. When a fix is merged, dropped or handed to you, the next
open finding starts. When none is open, the next area is searched. The same area is
never searched twice for the same category while its own files are unchanged. A change
outside the area does not count. This goes on until
nothing is left to search, `session_end` has passed, a usage limit is reached, or you
press Stop. `max_open_fixes` and the single merge lane still apply, so pull requests
do not pile up.

Rejected work goes back with the reviewer's reason and is tried once more in a
later cycle. After two failed attempts it is dropped. A draft whose work was sent
back is closed, unless someone else has changed it.

A fix counts only for findings where it changed both the code and a listed test.
Anything else the author claimed returns to the queue. A finding the owner
approved is always fixed alone, so the approval covers the whole change.

An attempt that ended without a usable answer, for example because a reviewer's reply
could not be read, does not count either. That finding goes to the end of the line.

Interruptions are not failed attempts. A run cut short by a usage limit or low
disk space is retried up to twice. A fix restarts if GitHub could not be reached
before the approval expired. After three restarts the finding is dropped, and the
log says why.

## What a pull request says

The title is one plain phrase of at most 72 characters that says what the change does.
The description says what was wrong, what changed, how it was tested, and what had
passed when it opened. A group has one line per problem.

The author writes the title, one sentence per problem and the summary of what changed.
Both reviewers see them, and the first one sends the change back if the title or a
problem line is wrong or unclear. The layout, the test line and the state line come from
KikiOps' own records. A fix from an older version has no such title, so its finding's
title is used, shortened to a whole phrase.

## Quick checks before the pull request

Without this list, every fix runs the full validation plan twice: before its pull
request and on the exact merge candidate. The plan may name the checks that are
enough before the pull request:

```json
"quick_checks": ["unit", "format"]
```

- Before the pull request, only these checks run, on the new test alone and on the fix.
- On the exact merge candidate every check runs, always. Quick results never count as
  that full run, so nothing merges on them.
- The pull request and both reviewers are told which checks came first and that this
  is not a full pass.
- One full run covers all findings fixed together in one pull request.

The list must include a check that runs the new tests of every area in `areas`. A fix
whose new test fails in none of them is sent back, and the log names the checks that ran.

A check outside the list can now fail for the first time on the merge candidate. The VM
then runs it on the base alone. If the base passes, the fix is sent back with the names
of those checks. If the base fails it too, the fix waits as described
[below](#when-the-base-branch-fails-its-own-checks). In both cases the draft is closed
and its place in the merge lane is free at once.

A check can run just the test files a fix changed. Give `{changed_paths}` as an argument
of its own, and KikiOps replaces it with a JSON list of the files that differ between the
base and the candidate:

```json
{"name": "changed-tests", "argv": ["/usr/bin/python3", "/opt/run_changed.py", "{changed_paths}"],
 "timeout_seconds": 600, "paths": []}
```

The program decides which of them are tests and must fail if one of those fails. The
reviewers are told that such a check covers no other tests. If a changed test file already
fails on the base, name another check that runs it there, or the fix is blamed for it. The list
holds at most 100 files, comes only from KikiOps' own Git diff, and is part of the check's
receipt.

## Formatting

The author has no formatter. The plan can name one:

```json
"format": {"argv": ["/usr/bin/python3", "/opt/format_files.py", "{changed_paths}"], "timeout_seconds": 60}
```

It runs in the same offline container as a check, on the project with the author's changes,
and prints one JSON object of path to new content as its last line. KikiOps applies it in
the author's own step, before the patch gets its digest, so both reviewers see the
formatted change. Only files the author changed may be in the answer. If the formatter
fails or answers anything else, the author's text stays and the ordinary format check
decides.

## Checks side by side

Checks run one after another unless the plan allows more:

```json
"parallel": {"checks": 3, "cpus": 8, "memory_mb": 9216}
```

At most that many containers run at once, and their limits together never exceed `cpus`
and `memory_mb`. Keep both within what the machine has, with room for its own work. A
check uses the plan's `resources` unless it names its own complete set:

```json
{"name": "analyze", "argv": ["/usr/bin/true"], "timeout_seconds": 600, "paths": [],
 "resources": {"cpus": 2, "memory_mb": 3072, "pids": 256, "workspace_mb": 2560}}
```

- Checks start in the order of the plan. One that does not fit yet holds back those after
  it, so put checks that should run together next to each other.
- The result does not depend on which check finishes first. A failed check does not stop
  the others. If a check cannot be run at all, those after it in the plan count as not run.
- A check that reaches its time limit beside others runs once more alone, and only that
  answer counts.
- Only the time limit in the plan gets that second look. A test suite's own timeout on a
  busy machine is an ordinary failure, so start with low totals and raise them from
  measurements.
- The state volume holds one archive for as long as its container runs. An archive
  includes the whole history if the plan sends it.

`"checks": 1` is the same as leaving `parallel` out. Setting or changing it changes the
plan, so [fixes in progress start over](#when-the-validation-plan-or-test-image-changes).

## Checks that did not run

The validation plan may list `known_gaps`: checks the operator knows it does not
run, why, and what covers them later.

```json
"known_gaps": [{"name": "device-build", "reason": "The test image has no device tools",
                "covered_by": "The release build"}]
```

Both reviewers see them as checks that did not run. An empty list is never shown as
"everything was checked". The final reviewer must refuse a change that could break
something only a missing check would catch.

If it finds nothing wrong with the change itself, it answers `checks_needed` instead
of `changes_requested`. Then:

- The fix keeps its patch and first review, and this is not a failed attempt.
- Its draft PR is closed, and it gives up its place in the merge lane. It does not count
  towards `max_open_fixes` or `max_waiting_findings`. Its files stay reserved until
  newer code is merged. After that a new fix may touch them too. If that fix merges
  first, this one goes back to the queue, and that is not a failed attempt.
- The log says which checks are missing. No agent works on it until the validation
  plan changes. It then goes through all the new checks, a new PR and a new final
  review, which may ask for more checks again.
- After seven days without a changed plan it is given up, and the log says so.

## When the validation plan or test image changes

Change the validation plan, the integration policy and the host enrollment together,
because all three name the plan. While the plan and the policy in the VM differ, no
fix is judged and the log says so.

A fix in progress keeps its patch, scope and first review. Everything after that
starts over with the new plan: its test must fail and pass again, then a new PR, the
full checks and the final review follow. The old draft is closed. This is not a failed
attempt. Pause KikiOps before editing these files: if they are edited and put back
while a pull request is being prepared, the fix can still lose an attempt. The move
to the new plan waits until a publication or merge request that may already be at
GitHub has settled. A fix that a check or reviewer already refused gets no second
chance this way.

## Pull requests merged by hand

KikiOps recognises its own pull request when it is merged with a merge commit. After
a squash or rebase merge it does not, because the commit is a different one. The
finding then goes back to the queue, and that is not a failed attempt.

## When the base branch fails its own checks

KikiOps repairs it. A failed check sends a fix back only when the fix or its new test
caused it. If the check passed on the base plus the new test, the fix broke it. If it
failed there too, or first ran on the merge candidate, the VM runs that one check on
the base alone. Only an answer from after the fix's own run counts. This uses the local
job allowance, not a model run.

When the base fails it as well, KikiOps files a ticket of the highest severity, "The
main branch fails analyze", with the end of the check's output:

- **It takes the ordinary path:** one author, a first review, the checks, a pull request,
  the full run, the final review and the merge.
- **The proof is the failing check itself.** It must fail on the unchanged base and pass
  with the repair. No new test is needed, so formatting, analysis and broken tests can be
  repaired too.
- **The author picks the files,** at most ten existing ones inside `areas` or named by the
  output. `owner_paths`, protected files and the risk rules apply as always.
- **Tests stay.** The author and both reviewers are told never to delete, skip or weaken a
  test or rule to get a pass. A repair cannot delete or empty a file at all.
- **It goes first.** No other work starts until the base passes. The repair itself waits
  while someone is editing a file that the output names. A finished fix keeps its
  patch and first review and waits, which is not a failed attempt. If the repair changed
  the same files, that fix returns to the queue uncounted.

There is one ticket for what fails now. If other checks start to fail, it is replaced by
one that names them all. After two failed attempts the log says so, and the same failure
gets a fresh ticket in the next daily cycle, or when newer code is merged, at most three in
one cycle.

The ticket closes by itself when the checks pass again: after someone's push, after which
the failed checks always run first, or because the failure was a passing one, such as a
timeout on a busy machine. Once per daily cycle the failed checks run on the base again.
If the validation plan changes, they are asked again under the new plan.

After that, new work starts again, and all checks of a waiting fix start over. No earlier
result is reused. Nothing is judged or published while one of these checks is queued or
running.

## Slow checks at night

Name checks that are too slow for every change in the plan's `nightly_checks`, and a time
in the policy, such as `"nightly_start": "02:00"`. They run on the base only, in the first
session after that time each day, and never for an ordinary fix. A failure becomes the
ticket described above, and the full run of that repair includes them. The reviewers are
told which checks run only at night.

A nightly check cannot also be a quick check, and at least one check without `paths` must
remain for every change.

## Usage limits

KikiOps reads the plan's own usage before a run instead of only counting runs. **These
limits apply to every standing policy, also one written before they existed.** To change
them, set the two fields. `0` switches a limit off.

| Left in any window | What happens |
| --- | --- |
| Under `usage_finish_only_percent` (30) | started fixes are finished, and no new search or fix starts |
| Under `usage_stop_percent` (10) | that provider is not used |

When a provider is not used, the other one takes over if it is authorized in the
configuration and known to have enough left. Otherwise agent runs stop, the log says
when the limit resets, and the first run after that continues. Tests need no plan and
go on. A review stays a separate run, whichever provider it uses.

Codex answers without a model run. Claude reports its usage only during a run, and may
leave it out, so KikiOps keeps the latest value until its reset time. Usage that is not
known is shown as such. The configured provider is then still used, with
`daily_max_jobs` as the limit, but it never counts as a reason to switch to it. Paid
use is never enabled, and a plan that reports it counts as empty. Only percentages,
window lengths and reset times are stored.

A finished fix can wait so long for a reset that its test results become too old to merge
on. The full checks then run again, up to three times, as soon as a review can follow.
This is no failed attempt.

## When no new work starts

| Reason | It ends when |
| --- | --- |
| The base fails its own checks | they pass, usually because KikiOps repaired them |
| Those checks are queued or running | they answer, or the local job allowance frees up |
| Those checks cannot be run on newer code | they can, which is tried once per daily cycle |
| `max_open_fixes` fixes are in progress, including ones that wait for the base | one of them ends |
| This cycle's searches or fixes have been used, or `session_end` has passed | the next daily cycle starts |
| A plan has too little left | its limit resets |
| Two fixes in a row ended without a usable answer from an agent or a check | the next daily cycle starts, or you press **Continue now** on a finding |
| Every area has been examined as it is now | code in one of them changes |
| The model allowance is used up | it frees up |
| Hosted workflows changed, or a pause | a person acts, or the next daily cycle clears an ordinary stop |
| A step was interrupted and something of it might still run | the machine has restarted since, or a person has checked |

## After a crash or a lost connection

If the whole machine restarted in the middle of a step, no process of that step can still
run. KikiOps then confirms with the container engine that none of its containers is left,
clears the old markers, writes one line in the log and continues. It does this only if the
system gives each start its own id, as Linux does, and that id changed. After a crash
without a restart, or if the engine does not answer, it waits for a person as before.

A read from GitHub that gets no answer is repeated four times, with pauses of two minutes in
all. If every attempt also has to time out, that takes up to seven minutes. A write is
never repeated: its outcome is settled by reading.

## Working alongside people

People can commit, push and merge to the same project at any time. KikiOps works
in its own copy and never writes to a person's checkout.

Only code merged to the base branch affects a fix in progress:

- **Other files changed.** The finished patch and its first review are kept. Its
  test must fail and pass again on the new code, then a new PR, the full checks
  and the final review follow. The old draft is closed.
- **The same files changed.** The newer code wins. The fix is dropped, and the
  finding returns to the queue for a later cycle.

A KikiOps PR that a person closes, pushes to or retargets is theirs. KikiOps
stops working on it and leaves it alone. Marking its draft ready is fine.

If the base branch is rewritten, KikiOps cannot follow it. No agent runs until
someone resets its copy, and every run says so. Resetting it by hand costs a fix
whose checks are still running one attempt. A fix that waits for the base returns to
the queue uncounted.

Newer code never counts as a failed attempt or a restart. A fix that a check or reviewer
already refused gets no second chance this way. The base waits only while a
publication or merge request is unsettled at GitHub.

Each fix, and each move to newer code, needs its own full copy of the project's
history in the VM. KikiOps deletes a copy once its fix has ended or moved on and
nothing can still read it. A copy with unexpected contents, or one whose merge or
publication is unsettled, is kept. The log says when one could not be deleted.

New fixes also stay out of files a person is still changing: uncommitted files in
`checkout`, and commits on its current branch that are not merged yet. The Mac
sends only their names. The log lists what is waiting. Other branches and other
checkouts are not seen.

## What the policy does not relax

Every existing gate still applies: protected paths, credential screening, exact
base and candidate binding, separate reviewers, repository rules, no hosted CI
and one merge at a time. Finding text is untrusted. It cannot choose its own risk
handling, widen scope or claim an owner's approval.

Work stops, and the log says why, when the hosted workflows change, a new
credential match appears, or an interruption may have left a process running. An
ordinary stop such as a usage limit is cleared once at the next daily cycle. A
pause requested by a person is never cleared, even if another stop follows it.

A merge request with no confirmed outcome is never sent again. It holds the lane,
and every run reports it, until GitHub confirms the merge or someone merges or
closes the PR.

GitHub cannot be told which base a merge expects. If other code lands in the same
moment, or a person merges the PR by hand, the merged result differs from the one
that was checked. The log then says so instead of claiming a checked merge.

Whether something is business logic is judged by the discovery agent and again by
both reviewers. That is a judgment, not proof. Put files that must always wait in
`owner_paths`.

## Configuration

Name a private sibling file with the project's `autonomy_policy`. It requires
`integration_policy` and `defect_policy: evidence_backed_proposals`.

```json
{"schema": 1, "enabled": true,
 "areas": ["packages/core", "packages/app/lib"],
 "owner_paths": ["packages/core/payments"],
 "max_open_fixes": 1, "max_waiting_findings": 6, "max_object_mb": 1024,
 "daily_start": "13:00", "timezone": "America/New_York"}
```

Optional fields, with their defaults: `fixes_per_cycle` (1), `searches_per_cycle` (1),
`usage_finish_only_percent` (30), `usage_stop_percent` (10), `nightly_start`, and
`session_end`, such as `"07:00"`, after which nothing new starts until `daily_start`.

`max_jobs` limits one session. Under a standing policy the next session simply goes on.
Without one, reaching it pauses the controller.

Credential reviews normally cover one exact commit, so any merge would block
later model runs. Adding `"carry": "unchanged_files"` to the private review file
keeps a reviewed match only for the byte-identical file at the same path. A new
or edited match still blocks.

On the Mac, create a private file outside every source checkout:

```json
{"schema": 1, "broker_config": "/private/kikiops/broker.json",
 "publication_state": "/private/kikiops/publications",
 "checkout": "/work/example", "log": "/private/kikiops/CHANGES.md"}
```

The broker configuration must include the reviewed `ready_events`. `checkout`
lends Git objects it already has and shows which files are being edited. Nothing
in it is changed.

## Updating KikiOps

Install a new version on the Mac before the VM, or on both together. An older Mac
version refuses publications that a newer VM prepared.

## Dashboard controls

Open the [Mac dashboard](../README.md#open-the-live-mac-dashboard) to follow one change across tasks. The Mac checks the enrolled VM controller identity. A read opens the existing SQLite database in read-only mode. A decision rechecks a held finding and the latest reassessment under the guest controller lock. No browser request can grant a merge exemption. Rework is a read-only analysis with the owner's feedback. Its finding remains held, and returns to the dashboard inbox once the analysis finishes. Neither Start nor Stop acknowledges recovery. **Check and continue** does, once KikiOps has found no process or container of the interrupted step.

## Commands

```sh
python3 -m kikiops autopilot --autopilot-config /private/kikiops/autopilot.json
python3 -m kikiops autopilot --autopilot-config /private/kikiops/autopilot.json --approve 12
python3 -m kikiops autopilot --autopilot-config /private/kikiops/autopilot.json --decline 12
```

The first command runs until nothing is left to do, and is safe to run often. The
other two answer a held finding. Approving one still sends it through every
check. KikiOps does not install a schedule.

The readable log is written to `log`, and the VM dashboard shows the same text.
Anything that needs the owner is listed first. Days and times in it use the
`timezone` of the first project with a policy.

To stop, run `pause` in the VM or set `enabled` to `false`. Work already sent to
GitHub still settles through its own receipt.
