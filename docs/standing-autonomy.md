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
4. The Mac opens a draft PR and reports the exact merge candidate. The VM runs
   the full validation plan on it, and a second reviewer decides.
5. The Mac moves the draft to ready and merges it.

Every agent must judge a change against the whole product: that the problem is
real and reachable, that the fix agrees with the other parts that implement or
describe the same rule, and that nothing it writes is a guess or incorrect. Both
reviewers check this themselves, including the summary shown in the log.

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
someone resets its copy, and every run says so.

Newer code never counts as a failed attempt or a restart. A fix that a check or reviewer
already refused gets no second chance this way. The base waits only while a
publication or merge request is unsettled at GitHub.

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
Anything that needs the owner is listed first.

To stop, run `pause` in the VM or set `enabled` to `false`. Work already sent to
GitHub still settles through its own receipt.
