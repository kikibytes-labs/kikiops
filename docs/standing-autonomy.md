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
5. The Mac moves the draft to ready and merges it.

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

Rejected work goes back with the reviewer's reason and is tried once more in a
later cycle. After two failed attempts it is dropped. A draft whose work was sent
back is closed, unless someone else has changed it.

A fix counts only for findings where it changed both the code and a listed test.
Anything else the author claimed returns to the queue. A finding the owner
approved is always fixed alone, so the approval covers the whole change.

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

KikiOps does not repair a base branch that fails its own checks. That needs a
push from someone else.

A failed check sends a fix back only when the fix or its new test caused it. If
the check passed on the base plus the new test, the fix broke it. If it failed
there too, or first ran on the merge candidate, the VM runs that one check on the base alone. Only an answer from
after the fix's own run counts. This uses the local job allowance, not a model
run.

When the base fails it as well, nothing could be merged. Until the base passes:

- No discovery and no new fix starts. Only a discovery run that was already queued,
  and the author run and first review of a fix that had already started, may still
  finish.
- A finished fix keeps its patch and first review and waits. This is not a failed
  attempt.
- The log says once which checks fail and that a push is needed. It says more only
  when other checks fail, when they cannot be run on newer code, or when they pass
  again.

It ends in one of three ways:

- **Newer code repairs it.** After every push, the checks that failed run on the
  new base before anything else starts.
- **The failure was a passing one,** such as a timeout on a busy machine. Once per
  daily cycle the failed checks run on the base again.
- **The owner changes the validation plan.** A waiting fix then goes through the new
  checks.

After that, new work starts again, and all checks of a waiting fix start over. No
earlier result is reused.

Nothing is judged or published while one of these checks is queued or running.

## When no new work starts

| Reason | It ends when |
| --- | --- |
| The base fails its own checks | they pass, or the validation plan changes |
| Those checks are queued or running | they answer, or the local job allowance frees up |
| Those checks cannot be run on newer code | they can, which is tried once per daily cycle |
| `max_open_fixes` fixes are in progress, including ones that wait for the base | one of them ends |
| Today's discovery run or new fix has been used | the next daily cycle starts |
| Every area has been examined on this code | newer code is merged |
| The model allowance is used up | it frees up |
| Hosted workflows changed, or a pause | a person acts, or the next daily cycle clears an ordinary stop |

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

Set `max_jobs` well above one cycle's work. Reaching it pauses the controller.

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
