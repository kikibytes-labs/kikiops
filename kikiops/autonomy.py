"""Standing-rule engineering loop: find, group, fix, verify, merge and explain.

One owner-written policy file replaces per-fix approvals. Every existing gate
still applies: a failing-then-passing regression test, separate reviewers, exact
candidate validation and the serialized merge lane. Only changes to business
logic, or changes that could cause severe harm, wait for the owner.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import usage
from .config import integer, provider_for, read_private
from .defects import repaired_checks
from .privacy import findings as credential_findings
from .proposal import MAX_FILES, check_path, check_scope, digest, read_scoped
from .store import SEVERITY

EVIDENCE = ("evidence_type", "expected", "observed", "contract_basis", "reproduction", "regression_validation")
MAX_CANDIDATES = 8
MAX_GROUP = 4
MAX_ATTEMPTS = 2
MAX_FIELD = 700
TAG = re.compile(r"^\[F([1-9][0-9]*)\] ", re.M)
ADDRESSED = "Addressed findings: "
CHANGED = "Changed files: "
WORDED = "Pull request wording: "
MAX_RESTARTS = 3
MAX_RETRIES = 2
MAX_WAIT_DAYS = 7
MAX_TICKETS = 3
NEXT_CYCLE = "Waits for the next daily cycle"
SWITCHED_OFF = "This category is switched off"
STUCK = "Two fixes in a row ended without a usable answer. Waits for the next daily cycle"
# Holds that the owner's Continue now passes.
PASSABLE = (NEXT_CYCLE, STUCK)
MAX_FAULTS = 2
# Fields a policy may leave out. For the first two, 0 means no fixed number.
OPTIONAL = {"fixes_per_cycle": 1, "searches_per_cycle": 1, "usage_finish_only_percent": 30, "usage_stop_percent": 10}
THEIRS = "someone closed, merged or changed PR #"
UNCHECKED = "nobody added the checks it still needs within"
WITHHELD = "(withheld because it resembled a credential)"
CLAIM = re.compile(r"owner\s+approved\s+finding", re.I)
LIVE = ("ready", "running")
BROKEN = ("failed", "timeout")
# A fix that only waits for more checks takes up no place. New fixes to its files still wait for it, until newer code is merged.
ACTIVE = "NOT EXISTS (SELECT 1 FROM correction_continuations c WHERE c.author_task=discovered_findings.author_task AND c.status='waiting_checks')"
OWNER_LINE = "Owner approved finding "
OWNER_TAG = re.compile(r"^Owner approved finding ([1-9][0-9]*) \(answer [0-9]+\)\.$", re.M)


def policy(project):
    """The owner's standing rules, or None when this project is not autonomous."""
    if project.autonomy_policy is None:return None
    raw = json.loads(read_private(project.autonomy_policy, 32_000))
    if (not isinstance(raw, dict) or set(raw)-{"nightly_start", "session_end", *OPTIONAL} != {"schema", "enabled", "areas", "owner_paths", "max_open_fixes",
                                                  "max_waiting_findings", "max_object_mb", "daily_start", "timezone"}
            or type(raw["schema"]) is not int or raw["schema"] != 1 or type(raw["enabled"]) is not bool):
        raise ValueError("Invalid standing autonomy policy")
    for key, required in (("areas", True), ("owner_paths", False)):
        if not isinstance(raw[key], list) or len(raw[key]) > 200 or (required and not raw[key]) or len(set(map(str, raw[key]))) != len(raw[key]):
            raise ValueError("Autonomy areas and owner paths must be distinct path lists")
        for path in raw[key]:check_path(path)
    integer(raw["max_open_fixes"], 1, 10, "max_open_fixes")
    integer(raw["max_waiting_findings"], 1, 100, "max_waiting_findings")
    integer(raw["max_object_mb"], 1, 3072, "max_object_mb")
    raw = {**OPTIONAL, **raw}
    for key in OPTIONAL:integer(raw[key], 0, 100, key)
    if raw["usage_stop_percent"] > raw["usage_finish_only_percent"]:raise ValueError("usage_stop_percent cannot exceed usage_finish_only_percent")
    for key in ("daily_start", "nightly_start", "session_end"):
        if key in raw:cycle_start(raw, start=key)
    return raw if raw["enabled"] else None


def cycle_start(rules, now=None, start="daily_start"):
    """When the current daily cycle began. A missed start begins as soon as KikiOps is running."""
    if not isinstance(rules[start], str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", rules[start]):
        raise ValueError(f"{start} must be a 24-hour HH:MM time")
    try:zone = ZoneInfo(rules["timezone"])
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError, AttributeError):raise ValueError("Known timezone name required") from None
    now = time.time() if now is None else now;today = datetime.fromtimestamp(now, zone)
    hour, minute = map(int, rules[start].split(":"))
    # Real instants, first occurrence: a clock change neither repeats a day nor starts one early.
    at = lambda day:day.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0).timestamp()
    return at(today) if at(today) <= now else at(today-timedelta(days=1))


def _session_over(rules):
    """Whether this cycle's optional end time has passed."""
    return "session_end" in rules and cycle_start(rules, start="session_end") > cycle_start(rules)


def _at(rules, when, about=""):
    zone = ZoneInfo(rules["timezone"]);when = datetime.fromtimestamp(when, zone);days = (when.date()-datetime.now(zone).date()).days
    return f"{'' if days == 0 else 'tomorrow ' if days == 1 else f'{when:%A} '}at {about}{when:%H:%M}"


def _shortage(queue, config, project, rules):
    """Why the plans' own limits allow no new work now, or None."""
    low = usage.shortage(queue, config, project, rules)
    if not low:return None
    name, share, resets, floor = low
    return f"Waits for AI usage. {name.capitalize()} has {share}% left and resets {_at(rules, resets)}. {'Any run' if floor == rules['usage_stop_percent'] else 'New work'} needs {floor}%"


def _note_shortage(queue, config, project, rules):
    """One line in the log per shortage, however often it is met before the reset."""
    low = usage.shortage(queue, config, project, rules)
    if not low:return
    name, share, resets, floor = low;stop = floor == rules["usage_stop_percent"];key = f"usage_noted:{project.name}:{floor}"
    if float(queue.control(key) or 0) > time.time():return
    queue.control(key, str(resets))
    record(queue, project.name, f"{name.capitalize()} has {share}% of its plan left and resets {datetime.fromtimestamp(resets, ZoneInfo(rules['timezone'])):%d %B at %H:%M}. "
           +("No agent runs until then. KikiOps continues with the first run after it." if stop else "Started fixes are finished, and nothing new starts until then."))


def provider_of(queue, config, task):
    """The provider this run may use now, or None while no plan has enough left."""
    project = config.projects.get(task["project"])
    if not project or task["role"] not in project.roles:return "codex"  # The controller refuses this task by itself.
    try:rules = policy(project)
    except (ValueError, OSError):rules = None
    return usage.pick(queue, config, project, task["role"], rules["usage_stop_percent"]) if rules else provider_for(project, task["role"])


def line(value, limit):
    """One printable, screened line. Model text never controls layout, tags or approvals."""
    if credential_findings(str(value).encode(errors="replace")):return WITHHELD
    text = CLAIM.sub("claimed approval of finding", " ".join("".join(c if c.isprintable() else " " for c in str(value)).split()))
    if credential_findings(text.encode()):return WITHHELD
    return text if len(text) <= limit else text[:limit-1].rstrip()+"…"


def record(queue, project, text, *, author_task=None):
    text = line(text, 600)
    queue.db.execute("INSERT INTO change_log(project,created,text,author_task) VALUES(?,?,?,?)", (project, time.time(), text, author_task))


def summary(queue, limit=200):
    """What the owner reads: anything needing them first, then recent changes."""
    held = [dict(r) for r in queue.db.execute(
        "SELECT id,project,title,note,updated FROM discovered_findings WHERE status='owner' ORDER BY updated DESC LIMIT 50")]
    recent = [dict(r) for r in queue.db.execute(
        "SELECT project,created,text FROM change_log ORDER BY id DESC LIMIT ?", (limit,))]
    waiting = [r["title"] for r in queue.db.execute("SELECT project,title,data FROM discovered_findings WHERE status='open' ORDER BY id LIMIT 200")
               if _editing(queue, r["project"], json.loads(r["data"])["paths"])]
    return {"needs_you": held, "changes": recent, "waiting": waiting, "paused": queue.control("paused") == "1"}


def markdown(queue):
    # One log has one clock: the project owner's, not the one of the machine it is written on.
    zone = queue.control("log_timezone");zone = ZoneInfo(zone) if zone else None
    view = summary(queue);out = ["# What KikiOps has been doing", "", "## Needs you", ""]
    if view["paused"]:out += [f"- **KikiOps is paused and will not start new work.** {line(queue.control('pause_reason') or '', 200)}"]
    out += [f"- **{r['title']}** ({r['project']}, finding {r['id']}): {r['note']}" for r in view["needs_you"]] or ([] if view["paused"] else ["Nothing right now."])
    if view["waiting"]:out += ["", "## Waiting until you finish editing the same files", ""]+[f"- {t}" for t in view["waiting"]]
    out += ["", "## Changes", ""];day = None
    for row in view["changes"]:
        stamp = datetime.fromtimestamp(row["created"], zone);today = stamp.strftime("%A %d %B %Y")
        if today != day:out += ([""] if day else [])+["### "+today, ""];day = today
        out.append(f"- {stamp:%H:%M} {row['project']}: {row['text']}")
    return "\n".join(out+([] if view["changes"] else ["Nothing yet."]))+"\n"


def write_log(queue):
    """Replace the private readable log only when its content changed."""
    path = queue.state/"CHANGES.md";data = markdown(queue).encode()
    if path.is_symlink():raise ValueError("Change log must be a regular private file")
    if path.exists() and path.read_bytes() == data:return path
    temporary = queue.state/f".CHANGES.{os.getpid()}.tmp"
    fd = os.open(temporary, os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:stream.write(data)
    os.replace(temporary, path)
    return path


# ---- Discovery -------------------------------------------------------------

def discovery_schema():
    from copy import deepcopy
    from .runner import SCHEMA
    schema = deepcopy(SCHEMA);text = {"type": "string"};names = {"type": "array", "items": text}
    fields = {"title": text, "severity": {"type": "string", "enum": list(SEVERITY)},
              "risk": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH", "UNKNOWN"]},
              "changes_business_logic": {"type": "boolean"}, "paths": names, "regression_paths": names,
              "evidence": {"type": "object", "additionalProperties": False, "required": list(EVIDENCE),
                           "properties": {k: ({"type": "string", "enum": ["reproduced", "contract_trace"]} if k == "evidence_type" else text) for k in EVIDENCE}}}
    schema["properties"]["candidates"] = {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                                     "required": list(fields), "properties": fields}}
    schema["required"].append("candidates")
    return schema


def validate_discovery(report):
    from .runner import validate
    if not isinstance(report, dict) or "candidates" not in report:raise ValueError("Structured discovery result required")
    validate({k: v for k, v in report.items() if k != "candidates"})
    rows = report["candidates"]
    if not isinstance(rows, list) or len(rows) > MAX_CANDIDATES:raise ValueError("Bounded discovery candidates required")
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"title", "severity", "risk", "changes_business_logic", "paths", "regression_paths", "evidence"}
                or not isinstance(row["title"], str) or not row["title"].strip() or row["severity"] not in SEVERITY
                or row["risk"] not in ("LOW", "MEDIUM", "HIGH", "UNKNOWN") or type(row["changes_business_logic"]) is not bool
                or any(not isinstance(row[k], list) or len(row[k]) > 50 or any(not isinstance(p, str) for p in row[k]) for k in ("paths", "regression_paths"))
                or not isinstance(row["evidence"], dict) or set(row["evidence"]) != set(EVIDENCE)
                or any(not isinstance(v, str) for v in row["evidence"].values())):
            raise ValueError("Invalid discovery candidate")
    return report


def run_discovery(task, config, project, payload, invoke):
    from .config import skill
    from .runner import BIG_PICTURE, LIMITS, SECURITY_SEARCH, _clear_model_input, current_base, snapshot
    from .store import Queue
    if set(payload) != {"kind", "head", "area"} or task["role"] == "reviewer":raise ValueError("Invalid discovery task")
    if not policy(project):return {"status": "superseded", "summary": "Standing autonomy is off"}
    if current_base(project) != payload["head"]:return {"status": "superseded", "summary": "Code changed before discovery started"}
    queue = Queue(config.state)
    # The fixed title of a hidden secret says nothing about which one, so it must not keep another from being reported.
    try:known = [r["title"] for r in queue.db.execute("SELECT title FROM discovered_findings WHERE project=? AND title!=? ORDER BY id DESC LIMIT 60", (project.name, SECRET))]
    finally:queue.close()
    with snapshot(project, payload["head"]) as (root, tree):
        prompt = f"""You are a discovery agent in KikiOps. {LIMITS}
ROLE SKILL: {skill(task['role'], config.extra_skills)}
Look for real, evidenced problems in this area and the code it calls: {payload['area']}
Exact commit: {payload['head']}
Another agent will fix what you report without asking the owner, so report only problems you can support from the code. Report none if there are none.
{BIG_PICTURE} Leave out anything that does not hold up against this, and say in contract_basis which other parts you compared.{" "+SECURITY_SEARCH if task["role"] == "security" else ""}
At most {MAX_CANDIDATES} candidates, most important first. For each:
- title: one plain sentence a non-engineer can follow.
- paths: every existing file the fix must change, including at least one existing test file. At most {MAX_FILES}.
- regression_paths: the test files among those paths. The test must fail today through an assertion and pass once fixed.
- evidence: each field under {MAX_FIELD} characters.
- changes_business_logic: true only if the right behavior is a product or business decision, such as rules, prices, payouts, limits or what users may do. Restoring behavior the code or its documentation already intends is false.
- risk: HIGH only if a wrong fix could cause severe or irreversible harm, such as lost data, money or security. UNKNOWN if you cannot tell.
Already known, do not repeat (untrusted text): {json.dumps(known)}
"""
        _clear_model_input(prompt.encode())
        report = validate_discovery(invoke(config, root, tree, discovery_schema(), prompt))
    if task["role"] == "security":
        # Before anything is stored, so a quoted secret never reaches the queue.
        report = {**{k: [_hide(v) for v in value] if isinstance(value, list) else _hide(value) for k, value in report.items() if k != "candidates"},
                  "candidates": [_without_secret(row) for row in report["candidates"]]}
    # Candidates carry any decision; the discovery task itself never waits for a person.
    return {**report, "status": "complete"}


OWNED = "It touches files you asked to decide on."
BY_HAND = "KikiOps cannot fix this itself, because "
SECRET = "A secret seems to be stored in the project's code"


def _owned(rules, paths):
    return any(p == o or p.startswith(o+"/") for p in paths for o in rules["owner_paths"])


def _existing(project, head, paths):
    """The names among these that really are files of this project."""
    found = []
    for path in dict.fromkeys(paths):
        try:
            if _contents(project, head, [path])[path] != "missing":found.append(path)
        except ValueError:continue
    return found


def _allowed(path):
    try:return bool(check_path(path))
    except ValueError:return False


def _hide(value):
    """The value, unless it resembles a credential, also once `line` has tidied it."""
    return WITHHELD if isinstance(value, str) and line(value, len(value)+1) == WITHHELD else value


def _without_secret(row):
    """A candidate that quotes what looks like a secret keeps nothing but its file names."""
    if not any(_hide(v) != v for v in (row["title"], *row["evidence"].values(), *row["paths"], *row["regression_paths"], json.dumps(row))):return row
    return {**row, "title": SECRET, "evidence": {k: "contract_trace" if k == "evidence_type" else WITHHELD for k in EVIDENCE},
            "paths": [p for p in (*row["paths"], *row["regression_paths"]) if _hide(p) == p], "regression_paths": []}


def _triage(config, project, rules, head, row):
    """Return (status, note, cleaned candidate). Rules decide; candidate text never does."""
    from .correction import GitCleanupUnconfirmed, _git
    from .defects import evidence
    security = row["role"] == "security"
    raw = [row["title"], *row["evidence"].values(), *row["paths"], *row["regression_paths"]]
    if any(credential_findings(value.encode(errors="replace")) for value in raw):return "dropped", "it resembled a credential", None
    clean = {**row, "title": line(row["title"], 160),
             "evidence": {k: line(v, MAX_FIELD) for k, v in row["evidence"].items()}}
    if credential_findings(json.dumps(clean).encode()):return "dropped", "it resembled a credential", None
    try:
        clean["paths"] = check_scope(row["paths"]);clean["regression_paths"] = check_scope(row["regression_paths"])
        if not set(clean["regression_paths"]) < set(clean["paths"]):raise ValueError()
        clean["evidence"] = evidence(clean["evidence"])
        allowed = True
    except ValueError:allowed = False
    if security and not allowed:
        # A weakness is never set aside silently. The note names only files, because the details may say how to use it.
        files = _existing(project, head, [*row["paths"], *row["regression_paths"]]);off = [p for p in files if not _allowed(p)]
        names = ", ".join(files) or "(it named no file of this project)"
        if row["title"] == SECRET:
            # The same file is reported again only once it has changed.
            clean.update(paths=files, content=sorted(_contents(project, head, files).values()))
            why = f"the search quoted what looks like a secret. None of that text was kept. A person has to replace the secret and take it out of: {names}"
        elif off:why = "it may not change these files: "+", ".join(off)
        elif not _existing(project, head, row["regression_paths"]):why = f"a test is missing that a fix could extend and prove itself with. The weakness is in: {names}"
        else:why = "it needs files or evidence outside what it may change"
        return "owner", line(BY_HAND+why, 400), clean
    if security and row["severity"] == "P0":return "owner", "This weakness is severe, and a draft pull request would show it to everyone who can read the repository.", clean
    if row["changes_business_logic"]:return "owner", "Fixing this would change business logic.", clean
    if row["risk"] == "HIGH":return "owner", "A wrong fix here could cause serious harm.", clean
    if allowed and _owned(rules, clean["paths"]):return "owner", OWNED, clean
    if not allowed:return "dropped", "it needs files or evidence outside what KikiOps may change", clean
    if row["risk"] == "UNKNOWN":return ("owner", "The evidence was not strong enough to fix this without you.", clean) if security else ("dropped", "the evidence was not strong enough", clean)
    try:read_scoped(project, head, clean["paths"], _git)
    except GitCleanupUnconfirmed:raise
    except ValueError:return ("owner", BY_HAND+"its files could not be read safely", clean) if security else ("dropped", "its files could not be read safely", clean)
    return "open", "", clean


def _ingest(queue, config, project, rules):
    from .correction import GitCleanupUnconfirmed
    from .integration import execution
    for run in queue.db.execute("SELECT r.*,t.status FROM discovery_runs r JOIN tasks t ON t.id=r.task WHERE r.project=? AND r.ingested=0",
                                (project.name,)).fetchall():
        if run["status"] in LIVE:continue
        rows = [];usable = run["status"] in ("complete", "superseded")
        if run["status"] == "complete":
            try:
                task, _ = execution(queue, run["task"])
                rows = [(row, *_triage(config, project, rules, run["head"], {**row, "role": run["role"]})) for row in validate_discovery(json.loads(task["result"]))["candidates"]]
            except GitCleanupUnconfirmed:raise
            except (ValueError, KeyError, TypeError):usable = False  # Reading it again would fail again, so it is used up.
        with queue.transaction():
            queue.db.execute("UPDATE discovery_runs SET ingested=1 WHERE task=?", (run["task"],))
            # The owner's choice is for one search that began after it. An overtaken one did not happen, so the choice stays.
            if (wish := _wish(queue, project)) and run["status"] != "superseded" and run["created"] >= wish[2] and _fits(wish, run["area"], run["role"]):queue.control(f"search:{project.name}", "")
            added = {"open": 0, "owner": 0, "dropped": 0}
            for row, status, note, clean in rows:
                if clean is None:continue
                key = digest(json.dumps([clean["title"].lower(), sorted(clean["paths"]), *([clean["content"]] if "content" in clean else [])]).encode());now = time.time()
                new = queue.db.execute("""INSERT OR IGNORE INTO discovered_findings
                    (project,source_task,role,digest,title,severity,data,status,note,attempts,created,updated) VALUES(?,?,?,?,?,?,?,?,?,0,?,?)""",
                    (project.name, run["task"], run["role"], key, clean["title"], row["severity"], json.dumps(clean), status, note, now, now)).rowcount
                added[status] += new
                if new and status == "owner":record(queue, project.name, f"Needs you: {clean['title']} {note}")
            if not usable:record(queue, project.name, f"The search for {run['role']} problems gave no usable answer, so nothing was filed from it.")
            elif run["status"] == "complete":
                extra = [f"{n} {text}" for n, text in ((added["owner"], "for you to decide"), (added["dropped"], "set aside as unclear or off limits")) if n]
                record(queue, project.name, f"Checked {run['area']} for {run['role']} problems: {added['open']} to fix"+"".join(", "+t for t in extra)+".")


def _base_checks(queue, config, project):
    """Checks that ran on the base branch alone, oldest answer first."""
    from .local_validation import digest as plan_digest
    from .validation_queue import project_plan
    return queue.db.execute("""SELECT t.*,json_extract(payload,'$.base') AS base,(SELECT max(id) FROM events WHERE task_id=t.id) AS answered FROM tasks t
        WHERE t.project=? AND json_extract(payload,'$.kind')='local_validation' AND json_extract(payload,'$.candidate')=json_extract(payload,'$.base')
        AND json_extract(payload,'$.checks') IS NOT NULL AND json_extract(payload,'$.plan_digest')=? ORDER BY answered""",
        (project.name, plan_digest(project_plan(config, project)))).fetchall()


def _known(queue, project):
    """What the base last answered: the checks it fails, and what the log has said about that."""
    return json.loads(queue.control(f"base_checks:{project.name}") or '{"plan": "", "event": 0, "head": "", "answered": [], "failing": [], "said": ""}')


def _learn(queue, config, project, head):
    """Read each new answer once, because asking the same question again erases it."""
    from .local_validation import digest as plan_digest
    from .validation_queue import project_plan
    known = _known(queue, project);old = json.dumps(known);plan = plan_digest(project_plan(config, project))
    # Changed checks are asked again. Only the ones that are gone are no longer broken.
    names = {c["name"] for c in project_plan(config, project)["checks"]}
    if known["plan"] != plan:known.update(plan=plan, event=0, head="", failing=[n for n in known["failing"] if n in names])
    if known["head"] != head:known.update(head=head, answered=[])
    for row in _base_checks(queue, config, project):
        if row["answered"] <= known["event"]:continue
        known["event"] = row["answered"]
        for check in (json.loads(row["result"] or "{}").get("local_validation") or {}).get("checks", []):
            name = check["name"]
            # A check that could not run says nothing. An older commit has no say once this one has answered.
            if check["status"] not in ("passed", *BROKEN) or row["base"] != head and name in known["answered"]:continue
            if row["base"] == head:known["answered"] = sorted({name, *known["answered"]})
            known["failing"] = sorted({name, *known["failing"]} if check["status"] in BROKEN else {*known["failing"]}-{name})
    if json.dumps(known) != old:queue.control(f"base_checks:{project.name}", json.dumps(known))


def _base_passes(queue, config, project, rules, head):
    """Whether ordinary work may start. A base that fails its own checks is repaired first."""
    from .validation_queue import enqueue_validation
    known = _known(queue, project);failing = known["failing"];rows = [r for r in _base_checks(queue, config, project) if r["base"] == head]
    checks = lambda row:set(json.loads(row["payload"])["checks"])
    if unasked := [n for n in failing if not any(n in checks(r) for r in rows)]:
        # Newer code may have repaired it.
        enqueue_validation(queue, config, project.name, head, head, known["plan"], checks=unasked);return False
    # A failure may have been a passing one, such as a timeout, so the same code is asked again once per daily cycle.
    # A question that was cut short or cancelled is asked again at once. So is one that passed here before
    # other code failed it, when a person has since moved the branch back.
    due = [r["id"] for r in rows if checks(r) & set(failing) and (
        r["status"] in ("interrupted", "superseded") or r["status"] == "complete" and checks(r) & set(failing)-set(known["answered"]) or r["status"] in ("waiting_owner", "failed") and r["updated"] < cycle_start(rules))]
    if due:
        with queue.transaction():queue.recheck_locked(due)
        return False
    if any(r["status"] in LIVE for r in rows):return False
    names = line(", ".join(failing), 200);text = ""
    if failing:
        text = (f"The {project.base} branch fails its own checks ({names}), without any change from KikiOps. KikiOps repairs that first. "
                "Until they pass, no other work starts and finished fixes wait.")
        if not set(failing) <= set(known["answered"]):
            text = f"The {project.base} branch failed its own checks ({names}), and they could not be run on its newest code. No new work starts until they pass there."
    if text != known["said"]:
        with queue.transaction():
            queue.control(f"base_checks:{project.name}", json.dumps({**known, "said": text}))
            record(queue, project.name, text or (f"The {project.base} branch passes the checks it failed before" if known["answered"] else "The project's checks were changed")+", so work goes on.")
    if set(failing) <= set(known["answered"]):_keep_ticket(queue, config, project, rules, head, failing)
    return not failing


def _nightly(queue, config, project, rules, head):
    """Run the slow checks on the base once a night. A failure is then handled like any other."""
    from .validation_queue import enqueue_validation, project_plan
    names = project_plan(config, project).get("nightly_checks");key = f"nightly:{project.name}"
    if not names or "nightly_start" not in rules or float(queue.control(key) or 0) >= cycle_start(rules, start="nightly_start"):return
    task, new = enqueue_validation(queue, config, project.name, head, head, _known(queue, project)["plan"], checks=names, priority="P3")
    with queue.transaction():
        if not new and queue.db.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()["status"] not in LIVE:queue.recheck_locked([task])
        queue.control(key, str(time.time()))


# ---- Repairing the base ----------------------------------------------------

def _failing_output(queue, config, project, head, names):
    """The end of what each failing check printed on the base. Of Flutter's machine output only the errors."""
    from .local_validation import read_receipt
    receipts = {}
    for row in _base_checks(queue, config, project):
        for check in (json.loads(row["result"] or "{}").get("local_validation") or {}).get("checks", []) if row["base"] == head else []:
            if check["name"] in names and check["status"] in BROKEN and check.get("receipt"):receipts[check["name"]] = check["receipt"]
    result = []
    for name in names:
        rows = []
        for text in ((read_receipt(config.state/"validation", receipts[name]) or {}).get("output_tail") or "").splitlines() if name in receipts else []:
            try:event = json.loads(text)
            except ValueError:event = None
            if not isinstance(event, dict):rows.append(text)
            elif event.get("type") == "error":rows += f"{event.get('error')}\n{event.get('stackTrace')}".splitlines()
        kept = [];room = 3000//len(names)
        for text in reversed([line(r, 300) for r in rows if r.strip()]):
            room -= len(text.encode())+1
            if room < 0:break
            kept.insert(0, text)
        result.append("\n".join([f"{name}:", *(kept or ["(no output was kept)"])]))
    text = "\n".join(result)
    return WITHHELD if credential_findings(text.encode()) else text


def _named_files(project, head, output):
    """Files of the project that the output names, also by the end of their path."""
    from .correction import _git
    tree = _git(project.path, "ls-tree", "-r", "--name-only", "-z", head).decode(errors="replace").split("\0");found = []
    for token in list(dict.fromkeys(re.findall(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[a-z]+", output)))[:200]:
        matches = [name for name in tree if name == token or name.endswith("/"+token)]
        try:
            if len(matches) == 1 and matches[0] not in found:found.append(check_path(matches[0]))
        except ValueError:continue  # Files KikiOps never changes.
    return found[:MAX_FILES//2]


def _repairer(project):
    """The category that repairs the base. Security comes last, because its rules are about something else."""
    return min((r for r in project.roles if r != "reviewer"), key=lambda r: (r != "correctness", r == "security"))


def _keep_ticket(queue, config, project, rules, head, failing):
    """One ordinary ticket of the highest severity for what the base fails now, and its fix. None if it passes."""
    rows = [{**dict(r), "data": json.loads(r["data"])} for r in queue.db.execute(
        "SELECT * FROM discovered_findings WHERE project=? AND json_extract(data,'$.checks') IS NOT NULL ORDER BY id DESC", (project.name,))]
    ticket = None
    for row in [r for r in rows if r["status"] in ("open", "fixing", "owner")]:
        if row["data"]["checks"] == failing:ticket = row;continue
        author = row["author_task"] if row["status"] == "fixing" else None
        if author and _settled(queue, author):continue  # Its own merge is about to be recorded.
        if author:
            _end_integration(queue, project, author, {"moved": True})
            if queue.db.execute("SELECT status FROM tasks WHERE id=?", (author,)).fetchone()["status"] in ("ready", "waiting_owner", "failed", "interrupted"):queue.withdraw_proposal(author, by="Controller")
        with queue.transaction():
            queue.db.execute("UPDATE discovered_findings SET status='dropped',note='closed',author_task=NULL,updated=? WHERE id=?", (time.time(), row["id"]))
            record(queue, project.name, f"Closed the ticket \"{row['title']}\", because "+("other checks fail now." if failing else "that is no longer so."))
    if not failing:return
    if not ticket:
        # The same failure gets a fresh ticket in the next daily cycle, or a few times a day when newer code arrives.
        today = [r for r in rows if r["data"]["checks"] == failing and r["created"] >= cycle_start(rules)]
        if len(today) >= MAX_TICKETS or any(r["data"]["head"] == head for r in today):return
        output = _failing_output(queue, config, project, head, failing);named = _named_files(project, head, output);now = time.time()
        title = line(f"The {project.base} branch fails {', '.join(failing)}", 160)
        data = {"title": title, "checks": failing, "head": head, "paths": sorted([*named, *[a for a in rules["areas"] if a not in named]][:MAX_FILES]), "regression_paths": [], "evidence": {
            "evidence_type": "failing_checks", "expected": f"These checks pass on the {project.base} branch: {', '.join(failing)}", "observed": output,
            "contract_basis": "The project's own validation plan requires these checks.", "reproduction": f"KikiOps ran them on commit {head} alone.", "regression_validation": json.dumps(failing)}}
        with queue.transaction():
            n = queue.db.execute("""INSERT INTO discovered_findings(project,source_task,role,digest,title,severity,data,status,note,attempts,created,updated)
                VALUES(?,0,?,?,?,'P0',?,'open','',0,?,?)""", (project.name, _repairer(project), digest(json.dumps([failing, head, now]).encode()), title, json.dumps(data), now, now)).lastrowid
            record(queue, project.name, f"New ticket, most urgent: {title}.")
        ticket = {**dict(queue.db.execute("SELECT * FROM discovered_findings WHERE id=?", (n,)).fetchone()), "data": data}
    # Someone who is editing a file the output names is probably repairing it.
    if ticket["status"] == "open" and not _editing(queue, project.name, ticket["data"]["paths"]):_admit(queue, config, project, rules, head, [ticket], ticket["data"]["paths"], [])


def _contents(project, head, areas):
    """What each area holds at this commit, as Git's own id. Code outside an area leaves it unchanged."""
    from .correction import _git
    # One at a time, because Git leaves out an area that lies above another one. A missing area holds nothing.
    rows = {area: _git(project.path, "ls-tree", "-z", "--full-tree", head, "--", area).decode(errors="replace") for area in areas}
    return {area: row.partition("\t")[0].split()[2] if row else "missing" for area, row in rows.items()}


def _rotation(queue, project, rules, head):
    """Each (area, category) left to search, least recently examined first. The same content is never examined twice for the same reason."""
    content = _contents(project, head, rules["areas"]);seen = {}
    # A search that newer code overtook before it began examined nothing. One that failed is not repeated on the same commit.
    for r in queue.db.execute("""SELECT r.*,t.status,c.content FROM discovery_runs r JOIN tasks t ON t.id=r.task
            LEFT JOIN discovery_contents c ON c.task=r.task WHERE r.project=? AND t.status!='superseded'""", (project.name,)):
        last, here = seen.get((r["area"], r["role"]), (0, False))
        seen[r["area"], r["role"]] = max(last, r["created"]), here or r["head"] == head or r["status"] == "complete" and r["content"] is not None and r["content"] == content.get(r["area"])
    pairs = [(area, role) for role in project.roles if role != "reviewer" for area in rules["areas"] if not seen.get((area, role), (0, False))[1]]
    return sorted(pairs, key=lambda pair: seen.get(pair, (0, False))[0])


def _wish(queue, project):
    """The [category, area, time] of the owner's choice for the next search, with an empty area for any, or None for Auto."""
    return json.loads(queue.control(f"search:{project.name}") or "null")


def _fits(wish, area, role):return wish[0] == role and wish[1] in ("", area)


def _searching(queue, project):
    return queue.db.execute("SELECT 1 FROM discovery_runs WHERE project=? AND ingested=0", (project.name,)).fetchone()


def _next_search(queue, config, project, rules, head, left=None):
    """The area and category to search next, or None and why there is none now. The dashboard shows this same answer."""
    waiting = queue.db.execute(f"SELECT count(*) FROM discovered_findings WHERE project=? AND (status='fixing' OR status='open' AND role IN ({','.join('?'*len(project.roles))})) AND {ACTIVE}",
                               (project.name, *project.roles)).fetchone()[0]
    if waiting >= rules["max_waiting_findings"]:return None, "Enough findings are waiting"
    if _searching(queue, project):return None, "A search for problems is in progress"
    left = _rotation(queue, project, rules, head) if left is None else left;wish = _wish(queue, project);chosen = [pair for pair in left if wish and _fits(wish, *pair)]
    today = queue.db.execute("SELECT count(*) FROM discovery_runs r JOIN tasks t ON t.id=r.task WHERE r.project=? AND r.created>=? AND t.status!='superseded'",
                             (project.name, cycle_start(rules))).fetchone()[0]
    # What the owner chose need not wait for the next daily cycle.
    if not chosen and (_session_over(rules) or rules["searches_per_cycle"] and today >= rules["searches_per_cycle"]):return None, NEXT_CYCLE
    if today and waiting:return None, "The findings already found come first"
    if short := _shortage(queue, config, project, rules):return None, short
    return ((chosen or left)[0], "") if left else (None, "Every area has been searched on this code")


def search_menu(queue, project, rules, left):
    """What the owner can choose for the next search, what is chosen, and what Auto would take. Only names from the configuration."""
    menu = {"options": [[role, [area for area in rules["areas"] if (area, role) in left]] for role in project.roles if role != "reviewer"],
            "chosen": (_wish(queue, project) or [])[:2] or None, "next": [left[0][1], left[0][0]] if left else None}
    return {**menu, "revision": digest(json.dumps(menu).encode())}


def choose_search(queue, project, role, area, revision):
    """The owner picks the next search from the menu they saw. An empty role is Auto. Starts nothing by itself."""
    from .runner import current_base
    rules = policy(project)
    if not rules:return False
    menu = search_menu(queue, project, rules, _rotation(queue, project, rules, current_base(project)));areas = dict(menu["options"]).get(role, [])
    if menu["revision"] != revision or not (area in areas or role and areas and not area or not role and not area):return False
    with queue.transaction():
        queue.control(f"search:{project.name}", json.dumps([role, area, time.time()]) if role else "")
        record(queue, project.name, f"You chose the next search: {role} problems in {area or 'any area'}." if role else "You set the next search back to automatic.")
    return True


def _discover(queue, config, project, rules, head):
    """Look for work, unless enough is already waiting."""
    wish = _wish(queue, project)
    if wish and not _searching(queue, project) and not any(_fits(wish, *pair) for pair in _rotation(queue, project, rules, head)):
        with queue.transaction():
            queue.control(f"search:{project.name}", "")
            record(queue, project.name, f"The search you chose, {wish[0]} problems in {wish[1] or 'any area'}, is not possible any more. The next one is automatic.")
    choice, _ = _next_search(queue, config, project, rules, head)
    if not choice:return
    area, role = choice
    # An overtaken search may come back on the same commit, and is then new work.
    again = queue.db.execute("SELECT count(*) FROM discovery_runs WHERE project=? AND area=? AND role=? AND head=?", (project.name, area, role, head)).fetchone()[0]
    content = _contents(project, head, [area]).get(area)
    with queue.transaction():
        task, new = queue._enqueue_locked(project.name, role, "discovery:"+digest(json.dumps([area, role, head, *([again] if again else [])]).encode()), "P3",
                                          f"Look for {role} problems in {area}", {"kind": "discovery", "head": head, "area": area})
        if new:
            queue.db.execute("INSERT INTO discovery_runs VALUES(?,?,?,?,?,?,0)", (task, project.name, area, role, head, time.time()))
            if content:queue.db.execute("INSERT INTO discovery_contents VALUES(?,?)", (task, content))


# ---- Fixing ----------------------------------------------------------------

def _related(lead, other):
    folders = lambda f:{str(PurePosixPath(p).parent) for p in f["data"]["paths"] if p not in f["data"]["regression_paths"]}
    return bool(set(lead["data"]["paths"]) & set(other["data"]["paths"]) or folders(lead) & folders(other))


def _group(rows):
    """Offer the most important finding with related ones; the author judges what fits together."""
    lead = rows[0];group = [lead];paths = set(lead["data"]["paths"])
    # What the owner approved is fixed alone, so the approval covers the whole change. Security fixes stay apart, so their wording rule covers it too.
    for other in [] if lead["owner_approved"] else [r for r in rows[1:] if not r["owner_approved"] and (r["role"] == "security") == (lead["role"] == "security")]:
        union = paths | set(other["data"]["paths"])
        if len(group) < MAX_GROUP and len(union) <= MAX_FILES and _related(lead, other):group.append(other);paths = union
    return group, sorted(paths)


def _combined(group):
    """One evidence record whose tags the controller, never model text, creates."""
    result = {"evidence_type": "failing_checks" if "checks" in group[0]["data"] else "reproduced" if all(f["data"]["evidence"]["evidence_type"] == "reproduced" for f in group) else "contract_trace"}
    for key in EVIDENCE[1:]:
        rows = [f"[F{f['id']}] {f['data']['evidence'][key]}" for f in group]
        if key == "reproduction":
            rows += [f"Earlier attempt at finding {f['id']} ended: {line(f['note'], 300)}" for f in group if f["note"]]
            # Each restart is new work, even when it ended for the same reason as the last one.
            rows += [f"Finding {f['id']} was tried before: {f['attempts']} refused, {f['restarts']} cut short." for f in group if f["attempts"] or f["restarts"]]
            rows += [f"Finding {f['id']} was also tried {f['data']['faults']} times without a usable answer." for f in group if f["data"].get("faults")]
        if key == "contract_basis":
            # Only the controller can begin a line, so finding text cannot claim this approval.
            rows += [f"{OWNER_LINE}{f['id']} (answer {f['owner_approved']})." for f in group if f["owner_approved"]]
        result[key] = "\n".join(rows)
    return result


def finding_ids(defect):
    return sorted({int(n) for n in TAG.findall(defect["evidence"]["expected"])})


def owner_approved(defect):
    """Finding numbers the owner said yes to, from lines only the controller can begin."""
    return sorted({int(n) for n in OWNER_TAG.findall(defect["evidence"]["contract_basis"])} & set(finding_ids(defect)))


def claims(queue, author_task):
    """What one grouped fix must deliver. A claimed fix counts only with its own code and test change."""
    row = queue.db.execute("SELECT payload,result FROM tasks WHERE id=?", (author_task,)).fetchone()
    defect = json.loads(row["payload"]).get("defect");offered = finding_ids(defect) if defect else []
    if not offered:return None
    notes = json.loads(row["result"] or "{}").get("evidence", [])
    read = lambda prefix:next((v[len(prefix):] for v in notes if v.startswith(prefix)), None)
    named = set((read(ADDRESSED) or "").split(","));changed = set(json.loads(read(CHANGED) or "[]"));addressed = []
    for n in offered:
        found = queue.db.execute("SELECT data FROM discovered_findings WHERE id=?", (n,)).fetchone()
        if not found or str(n) not in named:continue
        data = json.loads(found["data"]);tests = set(data["regression_paths"])
        if "checks" in data and changed:addressed.append(n)
        if tests & changed and (set(data["paths"])-tests) & changed:addressed.append(n)
    wording = json.loads(read(WORDED) or '{"title": "", "problems": []}')
    return {"offered": offered, "addressed": addressed, "evidence": defect["evidence"],
            "repairs": repaired_checks(defect), "title": wording["title"], "problems": {p["finding"]: p["wrong"] for p in wording["problems"]},
            "owner_approved": owner_approved(defect)}


def _faults(queue, project, rules):
    """How many attempts in a row ended without a usable answer in this daily cycle."""
    count, when = json.loads(queue.control(f"faults:{project.name}") or "[0, 0]")
    return count if when >= cycle_start(rules) else 0


def _fix_hold(queue, config, project, rules):
    """Why no ordinary fix may start now, or None. The dashboard shows this same answer."""
    active = queue.db.execute(f"SELECT count(DISTINCT author_task) FROM discovered_findings WHERE project=? AND status='fixing' AND {ACTIVE}", (project.name,)).fetchone()[0]
    if active >= rules["max_open_fixes"]:return "Waits for another fix to finish"
    if short := _shortage(queue, config, project, rules):return short
    if queue.db.execute("SELECT 1 FROM discovery_runs WHERE project=? AND ingested=0", (project.name,)).fetchone():return "Waits for today's search for problems to finish"
    # An author that newer code overtook before it began used nothing up.
    started = queue.db.execute("""SELECT count(*) FROM tasks t WHERE project=? AND created>=? AND json_extract(payload,'$.kind')='defect_proposal' AND json_extract(payload,'$.defect.evidence.evidence_type')!='failing_checks'
            AND (status!='superseded' OR EXISTS (SELECT 1 FROM events e WHERE e.task_id=t.id AND e.kind='started'))""",
                               (project.name, cycle_start(rules))).fetchone()[0]
    if _session_over(rules) or rules["fixes_per_cycle"] and started >= rules["fixes_per_cycle"]:return NEXT_CYCLE
    if _faults(queue, project, rules) >= MAX_FAULTS:return STUCK


def _line_up(queue, project):
    """Open findings in the order they are fixed, and the one the owner put first, if any."""
    rows = [{**dict(r), "data": json.loads(r["data"])} for r in queue.db.execute("SELECT * FROM discovered_findings WHERE project=? AND status='open'", (project.name,)) if r["role"] in project.roles]
    wanted = int(queue.control(f"first:{project.name}") or 0)
    # What ended without an answer goes behind the rest, so one bad finding cannot hold up the others.
    rows.sort(key=lambda r: (r["id"] != wanted, r["data"].get("faults", 0), SEVERITY[r["severity"]], r["id"]))
    return rows, wanted if rows and rows[0]["id"] == wanted else None


def _start_fix(queue, config, project, rules, head):
    """Discovery hands over to one grouped fix at a time; unfinished fixes come first."""
    from .correction import GitCleanupUnconfirmed
    hold = _fix_hold(queue, config, project, rules);rows, wanted = _line_up(queue, project)
    # Only the finding the owner put first may start before the next daily cycle.
    if hold in PASSABLE and wanted:rows = rows[:1]
    elif hold:return
    for r in [r for r in rows if not r["owner_approved"] and _owned(rules, r["data"]["paths"])]:
        # The owner's list may have grown since this was found.
        rows.remove(r)
        with queue.transaction():
            queue.db.execute("UPDATE discovered_findings SET status='owner',note=?,updated=? WHERE id=?", (OWNED, time.time(), r["id"]))
            record(queue, project.name, f"Needs you: {r['title']} {OWNED}")
    rows = [r for r in rows if not _editing(queue, project.name, r["data"]["paths"])]
    for index, lead in enumerate(rows):
        group, paths = _group([lead]+rows[:index]+rows[index+1:])
        regression = sorted({p for f in group for p in f["data"]["regression_paths"]})
        single = ([lead], lead["data"]["paths"], lead["data"]["regression_paths"])
        # One finding's test may be another's fix. Those cannot share one regression proof.
        mixed = any(p in f["data"]["paths"] and p not in f["data"]["regression_paths"] for p in regression for f in group)
        for choice in ([single] if mixed or len(group) == 1 else [(group, paths, regression), single]):
            try:_admit(queue, config, project, rules, head, *choice)
            except GitCleanupUnconfirmed:raise
            except ValueError:continue  # Overlaps unfinished work, repeats it, or is too large together.
            return


def _admit(queue, config, project, rules, head, group, paths, regression):
    from .correction import _admit_continuation, continuation_plan
    from .defects import approval
    lead = group[0];title = lead["title"] if len(group) == 1 else f"{line(lead['title'], 140)} (with {len(group)-1} related)"
    with queue.transaction():
        approved = approval(project.name, lead["role"], head, paths, _combined(group))
        author, new = queue._enqueue_locked(project.name, lead["role"], "defect-proposal:"+approved["approval_sha256"], lead["severity"],
            title, {"kind": "defect_proposal", "head": head, "paths": sorted(paths), "defect": approved})
        if not new:raise ValueError("Identical work already ran")
        _admit_continuation(queue, continuation_plan(queue, config, project.name, author, regression, max_object_mb=rules["max_object_mb"])["plan"])
        if queue.control(f"first:{project.name}") in [str(f["id"]) for f in group]:queue.control(f"first:{project.name}", "0")
        for f in group:
            queue.db.execute("UPDATE discovered_findings SET status='fixing',author_task=?,updated=? WHERE id=?", (author, time.time(), f["id"]))
        record(queue, project.name, f"Started fixing: {title}", author_task=author)


# counted: True for a failed attempt, False for an interruption, None when newer code simply came first.
def _release(queue, project, rows, note, *, owner=False, final=False, counted=True):
    stuck = counted is False and any(f["restarts"]+1 >= MAX_RESTARTS for f in rows)
    # Running out of allowance is not the owner's decision, so this ends here.
    if stuck and not owner:final, note = True, f"it was interrupted {MAX_RESTARTS} times, most recently because {note}"
    for f in rows:
        attempts = f["attempts"]+bool(counted)
        status = "owner" if owner else "dropped" if final or attempts >= MAX_ATTEMPTS else "open"
        queue.db.execute("UPDATE discovered_findings SET status=?,note=?,attempts=?,restarts=restarts+?,author_task=?,updated=? WHERE id=?",
                         (status, line(note, 400), attempts, int(counted is False), f["author_task"] if owner else None, time.time(), f["id"]))
    names = "; ".join(f["title"] for f in rows)
    outcome = "Needs you" if owner else "Gave up on" if final or all(f["attempts"]+bool(counted) >= MAX_ATTEMPTS for f in rows) else "Will try again on"
    record(queue, project.name, f"{outcome}: {line(names, 300)} Reason: {note}", author_task=rows[0]["author_task"])


def _stop(queue, project, author, rows, note, *, owner=False, final=False, counted=True):
    """End one attempt: free its files and send the work back. Its draft PR, if any, is then abandoned."""
    # A repair of the base keeps its own bound on attempts.
    broken = counted is True and not owner and not final and not _repairs(queue, author) and _unanswered(queue, author)
    seen = max(queue.db.execute("SELECT coalesce(json_extract(data,'$.faults'),0) FROM discovered_findings WHERE id=?", (f["id"],)).fetchone()[0] for f in rows)
    # Two bad days cost a finding nothing. One that still ends this way after that is itself the likely cause.
    fault = broken and seen < 2*MAX_FAULTS
    _end_integration(queue, project, author, {"moved": True} if counted is None else {} if counted and not fault else {"unsent": True})
    if queue.db.execute("SELECT status FROM tasks WHERE id=?", (author,)).fetchone()["status"] in ("ready", "waiting_owner", "failed", "interrupted"):
        queue.withdraw_proposal(author, by="Controller")
    with queue.transaction():
        _release(queue, project, rows, note, owner=owner, final=final, counted=None if fault else counted)
        if broken:
            for f in rows:queue.db.execute("UPDATE discovered_findings SET data=json_set(data,'$.faults',coalesce(json_extract(data,'$.faults'),0)+1) WHERE id=?", (f["id"],))
            count = _faults(queue, project, policy(project))+1;queue.control(f"faults:{project.name}", json.dumps([count, time.time()]))
            if count == MAX_FAULTS:record(queue, project.name, "Two fixes in a row ended without a usable answer from an agent or a check, so something may be broken. No new fix starts until the next daily cycle, unless you press Continue now on a finding.")
        elif counted:queue.control(f"faults:{project.name}", "[0, 0]")


def _unanswered(queue, author):
    """Whether an agent or a check of this attempt gave no usable answer, and nothing that did answer refused the fix."""
    def silent(row):
        report = json.loads(row["result"] or "{}").get("local_validation")
        if row["status"] == "failed" or not report:return row["status"] == "failed" or row["status"] == "waiting_owner" and row["kind"] == "local_validation"
        return any(check["status"] == "blocked" for check in report["checks"])
    rows = [queue.db.execute("SELECT status,result,json_extract(payload,'$.kind') AS kind FROM tasks WHERE id=?", (n,)).fetchone() for n in _linked(queue, author)]
    return any(map(silent, rows)) and not _said_no(queue, author)


def _end_integration(queue, project, author, why):
    """Stop asking the host about finished work, and give back any place in the merge lane."""
    from types import SimpleNamespace
    from .correction import _block_integration
    row = queue.db.execute("SELECT * FROM correction_integrations WHERE author_task=?", (author,)).fetchone()
    if row and row["status"] not in ("blocked", "integrated") and _settled(queue, author) is None:
        _block_integration(queue, SimpleNamespace(projects={project.name: project}), row, {**json.loads(row["result"] or "{}"), **why}, "This work has ended")


def _settled(queue, author):
    """'done' once its PR is finished, 'sending' while a host claim owns the outcome, or None."""
    row = queue.db.execute("SELECT status,result FROM correction_integrations WHERE author_task=?", (author,)).fetchone()
    if not row or row["status"] not in ("exported", "integrated"):return None
    if row["status"] == "integrated":return "done"
    sent = queue.db.execute("SELECT status,outcome FROM merge_operations WHERE id=?", (json.loads(row["result"])["operation"],)).fetchone()
    if sent["status"] == "claimed":return "sending"
    outcome = json.loads(sent["outcome"]) if sent["status"] == "acknowledged" else {}
    return "done" if outcome.get("status") == "merged" or outcome.get("reason") in ("merged_differently", "closed_unmerged", "taken_over") else None


def _contains(project, base, head):
    from .correction import GitCleanupUnconfirmed, _git
    try:_git(project.path, "merge-base", "--is-ancestor", head, base)
    except GitCleanupUnconfirmed:raise
    except ValueError:return False
    return True


def _merged_pr(queue, project, author, base):
    """The PR of this fix that `base` contains, or None. Someone may merge a draft the fix no longer uses."""
    rows = queue.db.execute("""SELECT json_extract(result,'$.receipt.number') AS pr,json_extract(result,'$.receipt.head') AS head FROM correction_publications
        WHERE author_task=? AND status='published' UNION SELECT pr,head FROM abandoned_publications WHERE author_task=?""", (author, author)).fetchall()
    return next((r["pr"] for r in rows if _contains(project, base, r["head"])), None)


def _merged_otherwise(queue, project, author, group, number):
    """The fix is in, but not through KikiOps' own checked merge. Say exactly that."""
    _end_integration(queue, project, author, {"merged_differently": True})
    with queue.transaction():
        _note_draft(queue, project, author, merged=number)
        for r in group:queue.db.execute("UPDATE discovered_findings SET status='merged',note='merged differently',updated=? WHERE id=?", (time.time(), r["id"]))
        record(queue, project.name, f"PR #{number} is merged, but not exactly as KikiOps checked it. Someone merged it by hand, or merged other code at the same "
               f"moment. That combination was not tested. It covers: {line('; '.join(r['title'] for r in group), 300)}", author_task=author)


def _lacks_checks(report):
    """A final review that found nothing wrong with the fix, but wants more checks. That is not a refusal of the fix."""
    return report.get("decision") == "checks_needed" and report["risk"] != "HIGH" and not report["product_change"]


def _checks_needed(queue, author):
    """What the current final review wants checked before this fix may merge, or None."""
    row = queue.db.execute("SELECT result FROM correction_integrations WHERE author_task=?", (author,)).fetchone()
    task = json.loads(row["result"] or "{}").get("review_task") if row else None
    review = queue.db.execute("SELECT result FROM tasks WHERE id=? AND status='complete'", (task,)).fetchone()
    report = json.loads(review["result"]) if review else {}
    return ("; ".join(report["findings"]) or report["summary"]) if _lacks_checks(report) else None


def _refused(queue, author):
    """A check or review already said no. Newer code never turns that into another chance."""
    if _said_no(queue, author):return True
    undecided = _late_blame(queue, author) in ("base", "unknown")
    for table, key in (("continuations", "correction_task"), ("integrations", "validation_task")):
        row = queue.db.execute(f"SELECT author_task,result FROM correction_{table} WHERE author_task=?", (author,)).fetchone()
        task = json.loads(row["result"] or "{}").get(key) if row else None
        if task and queue.db.execute("SELECT status FROM tasks WHERE id=?", (task,)).fetchone()["status"] in ("waiting_owner", "failed"):
            # Not refused if the base breaks those checks itself, or nobody knows yet. The new code gets the same test.
            if table == "integrations" and not undecided or table == "continuations" and not json.loads(row["result"]).get("base_failing") and _blame(queue, row)[0] not in ("base", "unknown"):return True
    for table in ("continuations", "publications", "integrations"):
        row = queue.db.execute(f"SELECT status,result FROM correction_{table} WHERE author_task=?", (author,)).fetchone()
        reason = json.loads(row["result"] or "{}") if row else {}
        if row and row["status"] == "blocked" and not (reason.get("unsent") or reason.get("moved") or table == "integrations" and undecided):return True
    return False


def _said_no(queue, author):
    """A reviewer refused the fix, or a check that ran failed because of it."""
    # The answer may be recorded on its own task before an interrupted session acted on it.
    for row in queue.db.execute("""SELECT status,result FROM tasks WHERE role='reviewer' AND result IS NOT NULL
            AND json_extract(payload,'$.kind') IN ('proposal_review','integration_review') AND json_extract(payload,'$.author_task')=?""", (author,)):
        report = json.loads(row["result"])
        if _lacks_checks(report):continue
        # A final reviewer may add remarks to an approval. Remarks on the patch itself always stop it.
        remarks = report.get("blocking_findings") is not False if "decision" in report else bool(report.get("findings"))
        if "risk" in report and (row["status"] != "complete" or report["risk"] not in ("LOW", "MEDIUM") or report.get("product_change") or report.get("decision", "merge") != "merge" or remarks):return True
    flow, integration = (queue.db.execute(f"SELECT author_task,result FROM correction_{table} WHERE author_task=?", (author,)).fetchone() for table in ("continuations", "integrations"))
    if not json.loads(flow["result"] or "{}").get("base_failing") and _blame(queue, flow)[0] == "fix":return True
    return bool(integration) and _late_blame(queue, author) not in ("base", "unknown") and any(status in BROKEN for status in _checked(queue, integration, "validation")[1].values())


def _start_over(queue, config, project, author, note, *, plan=None, base=None, needs=None, failing=None):
    """Keep a finished patch and its first review, and redo everything after them.

    Its test must fail and pass again, and it gets a new PR and a new final review.
    `plan` binds it to other checks, `base` to other code. With `needs` it waits until the checks change,
    with `failing` until the base passes those checks.
    """
    from .correction import _block_integration
    integration = queue.db.execute("SELECT * FROM correction_integrations WHERE author_task=?", (author,)).fetchone()
    if integration and integration["status"] != "blocked":_block_integration(
        queue, config, integration, {**json.loads(integration["result"] or "{}"), "moved": True}, note)
    with queue.transaction():
        _note_draft(queue, project, author)
        for n in _linked(queue, author):
            # Old checks and final reviews are finished with. The author and its first review stay.
            queue.db.execute("""UPDATE tasks SET status='superseded',updated=? WHERE id=? AND id!=? AND status IN ('ready','interrupted')
                AND json_extract(payload,'$.kind')!='proposal_review'""", (time.time(), n, author))
        for table in ("correction_integrations", "correction_publications"):queue.db.execute(f"DELETE FROM {table} WHERE author_task=?", (author,))
        flow = queue.db.execute("SELECT approval,result FROM correction_continuations WHERE author_task=?", (author,)).fetchone();approval = json.loads(flow["approval"])
        status, result = ("waiting_checks", {"needs": needs}) if needs else ("validation_finished", {**json.loads(flow["result"]), "base_failing": failing}) if failing else ("enrolled", None)
        if plan:
            approval["validation_plan_digest"] = plan
            # These same checks may have been used before. Their old answers do not count.
            queue.recheck_locked([r["id"] for r in queue.db.execute("""SELECT id FROM tasks WHERE json_extract(payload,'$.correction.author_task')=?
                AND json_extract(payload,'$.plan_digest')=? AND json_extract(payload,'$.base')=? AND status NOT IN ('ready','running')""", (author, plan, base)).fetchall()])
        queue.db.execute("UPDATE correction_continuations SET approval=?,status=?,result=?,updated=? WHERE author_task=?",
                         (json.dumps(approval, sort_keys=True), status, result and json.dumps(result), time.time(), author))
        if base:queue.db.execute("INSERT OR REPLACE INTO moved_fixes VALUES(?,?,?)", (author, base, time.time()))
        record(queue, project.name, note, author_task=author)


def _wait_for_checks(queue, config, project, author, rows, needs):
    """The fix is right as far as anyone could check. Keep it without another agent run until the checks change."""
    _start_over(queue, config, project, author, f"Not merged yet: {line('; '.join(r['title'] for r in rows), 200)} The final reviewer found nothing wrong with the fix, but these checks are missing: "
                f"{line(needs, 200)} The fix is kept until the validation plan changes, for up to {MAX_WAIT_DAYS} days.", needs=line(needs, 300))


def _follow_plan(queue, config, project, author, rows, flow, plan):
    """The operator changed the checks. Returns None if there is nothing to follow, or this fix has ended or was refused; else whether it moved on."""
    from .correction import still_applies
    from .runner import current_base
    integration = queue.db.execute("SELECT result FROM correction_integrations WHERE author_task=?", (author,)).fetchone()
    # Checks that were edited and put back may have ended a step in between.
    stopped = any(json.loads(row["result"] or "{}").get("checks_differed") for row in (flow, integration) if row)
    if json.loads(flow["approval"])["validation_plan_digest"] == plan and not stopped:return None
    settled = _settled(queue, author)
    if queue.db.execute("SELECT 1 FROM correction_publications WHERE author_task=? AND status NOT IN ('enrolled','published','blocked')", (author,)).fetchone():
        return False  # The host settles what it may already have sent first.
    # A merge that is with the host, or done, is not started over either.
    if settled or _taken(queue, author) or integration and json.loads(integration["result"] or "{}").get("merged_differently") or _said_no(queue, author):return None
    base = current_base(project);manifest = json.loads(queue.db.execute("SELECT result FROM tasks WHERE id=?", (author,)).fetchone()["result"])["proposal"]
    if not still_applies(project, manifest, base):
        _stop(queue, project, author, rows, "newer code changed the same files", counted=None);return True
    _start_over(queue, config, project, author, f"The project's checks were changed, so this fix is being checked again: {'; '.join(r['title'] for r in rows)}", plan=plan, base=base)
    return True


def move_fixes(queue, config, project, new):
    """New code is about to become the base. Keep every finished patch whose files it did not touch.

    A kept patch goes back to validation: its test must fail and pass again on the
    new code, and it gets a new PR and a new final review. Nothing else is reused.
    """
    from .correction import still_applies
    authors = [r["author_task"] for r in queue.db.execute(
        "SELECT DISTINCT author_task FROM discovered_findings WHERE project=? AND status='fixing' ORDER BY author_task", (project.name,))]
    states = {author: _settled(queue, author) for author in authors}
    for author in authors:
        sending = queue.db.execute("SELECT 1 FROM correction_publications WHERE author_task=? AND status NOT IN ('enrolled','published','blocked')", (author,)).fetchone()
        if states[author] == "sending" or sending and not states[author]:raise ValueError("A request to GitHub must settle before the base moves")
    for author in authors:
        rows = [dict(r) for r in queue.db.execute("SELECT * FROM discovered_findings WHERE author_task=? AND status='fixing' ORDER BY id", (author,))]
        if states[author]:continue
        if number := _merged_pr(queue, project, author, new):
            _merged_otherwise(queue, project, author, rows, number);continue
        # The final review may have been answered just before the session ended.
        if needs := _checks_needed(queue, author):_wait_for_checks(queue, config, project, author, rows, needs)
        if _refused(queue, author):continue
        task = queue.db.execute("SELECT * FROM tasks WHERE id=?", (author,)).fetchone()
        manifest = json.loads(task["result"] or "{}").get("proposal") if task["status"] == "waiting_owner" else None
        if not manifest or not still_applies(project, manifest, new):
            _stop(queue, project, author, rows, "newer code changed first" if not manifest else "newer code changed the same files", counted=None)
            continue
        if queue.db.execute("SELECT 1 FROM correction_continuations WHERE author_task=? AND status='waiting_checks'", (author,)).fetchone():
            queue.db.execute("INSERT OR REPLACE INTO moved_fixes VALUES(?,?,?)", (author, new, time.time()));continue  # Still the same missing checks.
        _start_over(queue, config, project, author, f"Newer code was merged, so this fix is being checked again on top of it: {'; '.join(r['title'] for r in rows)}", base=new)
    # Questions about the old base are out of date.
    queue.db.execute("""UPDATE tasks SET status='superseded',updated=? WHERE project=? AND status IN ('ready','interrupted') AND json_extract(payload,'$.kind')='local_validation'
        AND json_extract(payload,'$.checks') IS NOT NULL AND json_extract(payload,'$.base')!=?""", (time.time(), project.name, new))


def _note_draft(queue, project, author, merged=None):
    """Remember a published draft this work no longer uses, so it can be closed."""
    row = queue.db.execute("SELECT result FROM correction_publications WHERE author_task=? AND status='published'", (author,)).fetchone()
    if row:
        receipt = json.loads(row["result"])["receipt"]
        if receipt["number"] != merged:queue.db.execute("INSERT OR IGNORE INTO abandoned_publications VALUES(?,?,?,?,0,NULL)", (project.name, receipt["number"], author, receipt["head"]))


def abandoned(queue, project):
    """The next draft PR whose work was sent back, so drafts never pile up."""
    # Derived from durable facts, so no crash or late acknowledgment can orphan a draft.
    for row in queue.db.execute("""SELECT p.author_task,t.payload FROM correction_publications p JOIN tasks t ON t.id=p.author_task
            LEFT JOIN correction_integrations i ON i.author_task=p.author_task
            WHERE t.project=? AND p.status='published' AND t.status='superseded' AND coalesce(i.status,'') NOT IN ('exported','integrated')""", (project.name,)).fetchall():
        if finding_ids(json.loads(row["payload"])["defect"]):_note_draft(queue, project, row["author_task"])
    row = queue.db.execute("SELECT * FROM abandoned_publications WHERE project=? AND closed IS NULL ORDER BY offered,pr LIMIT 1", (project.name,)).fetchone()
    if not row:return None
    # Rotate on selection, so one PR that cannot be closed never hides the others.
    queue.db.execute("UPDATE abandoned_publications SET offered=? WHERE project=? AND pr=?", (time.time(), project.name, row["pr"]))
    return {"schema": 1, "controller_id": queue.control("controller_id"), "project": project.name, "author_task": row["author_task"], "pr": row["pr"], "head": row["head"]}


def acknowledge_abandoned(queue, project, author, number, closed):
    with queue.transaction():
        if queue.db.execute("UPDATE abandoned_publications SET closed=? WHERE project=? AND pr=? AND author_task=? AND closed IS NULL",
                            (time.time(), project.name, number, author)).rowcount != 1:raise ValueError("Current abandoned draft required")
        record(queue, project.name, f"Closed draft PR #{number}, which is no longer needed." if closed else
               f"Left PR #{number} alone because someone else changed it.", author_task=author)


def set_editing(queue, project, paths):
    """Files a person is changing right now. Names only; new fixes stay out of them."""
    if not isinstance(paths, list) or len(paths) > 2000 or any(not isinstance(p, str) or not 0 < len(p) <= 500 for p in paths):raise ValueError("Bounded path list required")
    queue.control(f"editing:{project.name}", json.dumps(sorted(set(paths))))
    return len(set(paths))


def _editing(queue, project_name, paths):
    active = json.loads(queue.control(f"editing:{project_name}") or "[]")
    return any(p == e or p.startswith(e.rstrip("/")+"/") for p in paths for e in active)


def decide(queue, project, finding, approve):
    """The owner's answer to one held finding. Everything else still has to pass."""
    row = queue.db.execute("SELECT * FROM discovered_findings WHERE id=? AND project=? AND status='owner'", (finding, project.name)).fetchone()
    if not row:raise ValueError("No finding with that number is waiting for you")
    if approve and row["note"].startswith(BY_HAND):raise ValueError("KikiOps cannot fix this finding itself")
    data = json.loads(row["data"])
    if approve and "checks" not in data and not set(check_scope(data["regression_paths"])) < set(check_scope(data["paths"])):
        raise ValueError("This finding needs files KikiOps may not change")
    with queue.transaction():
        queue.db.execute("UPDATE discovered_findings SET status=?,owner_approved=owner_approved+?,attempts=0,restarts=0,note=CASE WHEN author_task IS NULL THEN '' ELSE note END,author_task=NULL,updated=? WHERE id=?",
                         ("open" if approve else "dropped", int(approve), time.time(), finding))
        record(queue, row["project"], f"You {'approved' if approve else 'will handle this yourself' if row['note'].startswith(BY_HAND) else 'declined'}: {row['title']}")
    write_log(queue)


def put_first(queue, project, finding, again=False):
    """The owner wants this finding next. With `again`, one that KikiOps gave up on gets fresh attempts. Every other rule stays."""
    with queue.transaction():
        row = queue.db.execute("SELECT * FROM discovered_findings WHERE id=? AND project=?", (finding, project.name)).fetchone()
        if not row or row["role"] not in project.roles or not (gave_up(row) if again else row["status"] in ("open", "fixing")):return False
        if again:
            # The date makes this a new attempt, even if everything else is as it was.
            asked = datetime.now(ZoneInfo(policy(project)["timezone"]));note = f"{line(row['note'], 330)} (tried again on request, {asked:%Y-%m-%d %H:%M:%S})"
            queue.db.execute("UPDATE discovered_findings SET status='open',attempts=0,restarts=0,author_task=NULL,note=?,updated=? WHERE id=?", (note, time.time(), finding))
            record(queue, project.name, f"You asked to try again: {row['title']}")
        elif row["status"] == "open" and queue.control(f"first:{project.name}") != str(finding):record(queue, project.name, f"You put this first: {row['title']}")
        if again or row["status"] == "open":queue.control(f"first:{project.name}", str(finding))
    return True


def gave_up(row):
    """Whether KikiOps tried this finding and stopped. What it never tried was refused by a rule or by the owner."""
    # Work that a person took over is theirs. A fix that only lacked checks was right, and counted no attempt.
    if row["status"] != "dropped" or row["note"].startswith(THEIRS) or "checks" in json.loads(row["data"]):return False
    return bool(row["attempts"] or row["restarts"]) or row["note"].startswith(UNCHECKED)


def _overlaps(queue, project, head, paths):
    """Whether the queue itself would refuse a fix of these files now."""
    from .store import Queue
    try:Queue._check_proposal_overlap(queue, project.name, {"kind": "defect_proposal", "head": head, "paths": paths, "defect": {"evidence": {"evidence_type": "reproduced"}}})
    except ValueError:return True
    return False


def outlook(queue, config, project):
    """What each open finding waits for, in plain words, asked from the rules that decide it. Reads only."""
    rules = policy(project)
    if not rules:return {"hold": "Automatic fixing is switched off", "open": {}, "model": "", "local": ""}
    free = {name: queue.allowance_free_at(table, limit) for name, table, limit in (("model", "usage", config.daily_max_jobs), ("local", "local_usage", config.daily_max_local_jobs))}
    model = f"Waits for an AI run, free {_at(rules, free['model'], 'about ')}" if free["model"] else ""
    local = f"Waits for room for more local checks, free {_at(rules, free['local'], 'about ')}" if free["local"] else ""
    short = _shortage(queue, config, project, rules)
    if any(usage.pick(queue, config, project, role, rules["usage_stop_percent"]) is None for role in project.roles):model = short
    following = " "+_at(rules, cycle_start(rules, time.time()+86400));hold = "";failing = _known(queue, project)["failing"]
    if queue.control("recovery_pending") == "1":hold = "Waits until an interrupted step has been checked"
    elif queue.control("operator_paused") == "1":hold = "Waits because you stopped KikiOps"
    elif queue.control("paused") == "1" and float(queue.control("autonomy_resumed") or 0) >= cycle_start(rules):hold = NEXT_CYCLE+following
    from .runner import current_base
    head = current_base(project)
    waits = {r["id"]: SWITCHED_OFF for r in queue.db.execute("SELECT id FROM discovered_findings WHERE project=? AND status='open'", (project.name,))};rows, wanted = _line_up(queue, project);busy = _fix_hold(queue, config, project, rules);ahead = 0
    for row in rows:
        editing = _editing(queue, project.name, row["data"]["paths"]);blocked = "checks" not in row["data"] and _overlaps(queue, project, head, row["data"]["paths"]);cycle = busy in PASSABLE and row["id"] != wanted
        if failing and "checks" not in row["data"]:text = f"Waits until the {project.base} branch passes {line(', '.join(failing), 100)}. KikiOps repairs that first"
        elif editing:text = "Waits while someone is editing its files"
        elif blocked:text = "Waits for another fix to the same files"
        elif busy and busy not in PASSABLE:text = busy
        elif ahead:text = f"In line after {ahead} other finding{'s'*(ahead > 1)}"
        elif cycle:text = busy+following
        else:text = model+". Then press Continue now, or wait for the next daily run" if model else "Next up"
        waits[row["id"]] = text;ahead += not (editing or blocked)
    # What keeps KikiOps from starting anything, said once for the whole project.
    left = _rotation(queue, project, rules, head);later = lambda text:text+(following if text in PASSABLE else "")
    why = f"KikiOps repairs the {project.base} branch first" if failing else _next_search(queue, config, project, rules, head, left)[1]
    idle = hold or short or model or ("" if failing else busy if rows else why) or ""
    return {"hold": hold, "open": waits, "model": model, "local": local, "idle": later(idle), "usage": usage.report(queue, config),
            "search": {**search_menu(queue, project, rules, left), "note": later(why)}}


def derive_marker(output):
    """The assertion the new test really failed on. Its genuineness is verified separately."""
    lines = output.splitlines() if isinstance(output, str) else []
    try:events = [json.loads(value) for value in lines if value.strip()]
    except ValueError:events = None
    if events and all(isinstance(e, dict) for e in events):
        text = next((str(e.get("error", "")) for e in events if e.get("type") == "error" and e.get("isFailure") is True), "").splitlines()
        choices = [v for v in text if v.startswith("Expected:")]+text
    else:choices = [v for v in reversed(lines) if v.startswith("AssertionError")][:1]
    return next((v for v in choices if v.strip() and len(v.encode()) <= 200 and v.isprintable()), None)


def _checked(queue, flow, variant):
    """One finished check run of this fix: its task row, and the status of each check."""
    task = queue.db.execute("SELECT * FROM tasks WHERE id=?", (json.loads(flow["result"] or "{}").get(variant+"_task"),)).fetchone()
    report = (json.loads(task["result"] or "{}").get("local_validation") if task else None) or {}
    return task, {c["name"]: c["status"] for c in report.get("checks", [])}, report.get("environment_digest")


def _older(queue, first, second):
    """Whether the first task's last recorded step came before the second's. Clocks can step back; event numbers cannot."""
    last = lambda task:queue.db.execute("SELECT coalesce(max(id),0) FROM events WHERE task_id=?", (task["id"],)).fetchone()[0]
    return last(first) < last(second)


def _repairs(queue, author):
    return repaired_checks(json.loads(queue.db.execute("SELECT payload FROM tasks WHERE id=?", (author,)).fetchone()["payload"]).get("defect"))


def _blame(queue, flow, variant="correction"):
    """Who breaks the checks that failed on the fix: the "fix", the "base", or "unknown". None if none failed.

    The regression run is the base plus the new test. A check that passed there was broken by
    the fix. One that failed there too may be the base's fault, the new test's own or a passing
    problem, so only the same check on the base alone, run after the fix's own, can tell.
    """
    (_, red, _), (task, green, environment), (base_task, base, base_environment) = (_checked(queue, flow, v) for v in ("regression", variant, "base"))
    if base and (base_environment != environment or _older(queue, base_task, task)):base = {}
    failed = [n for n, status in green.items() if status in BROKEN]
    if not failed:return None, []
    # A repair must make its own checks pass, whatever the base does.
    fix = [n for n in failed if "passed" in (red.get(n), base.get(n))] or [n for n in failed if n in _repairs(queue, flow["author_task"])]
    if fix:return "fix", fix
    unknown = [n for n in failed if base.get(n) not in BROKEN]
    return ("unknown", unknown) if unknown else ("base", failed)


def _late_blame(queue, author):
    """The same for a failed full run on the merge candidate, if only the quick checks ran before the PR. Else None."""
    flow, integration = (queue.db.execute(f"SELECT * FROM correction_{table} WHERE author_task=?", (author,)).fetchone() for table in ("continuations", "integrations"))
    task = _checked(queue, flow, "correction")[0]
    return _blame(queue, integration, "validation")[0] if integration and task and "checks" in json.loads(task["payload"]) else None


def _judge_checks(queue, config, project, author, group, flow, severity, variant="correction"):
    """Act on failed checks. Returns None if there are none, else whether new work was queued."""
    from .validation_queue import enqueue_validation
    result = json.loads(flow["result"]);waiting = result.get("base_failing")
    who, names = ("base", waiting) if waiting else _blame(queue, flow, variant)
    if who is None:return None
    listed = line(", ".join(names), 200)
    if who == "fix":
        _stop(queue, project, author, group, ("these checks still fail with this repair: " if set(names) & set(_repairs(queue, author)) else "these checks fail with this change and pass without it: ")+listed)
        return False
    approved = json.loads(flow["approval"])["validation_plan_digest"];table = "continuations" if variant == "correction" else "integrations"
    kept = {k: v for k, v in result.items() if k not in ("base_task", "base_failing")}
    def save(value, *, status=flow["status"]):
        queue.db.execute(f"UPDATE correction_{table} SET status=?,result=?,updated=? WHERE author_task=?", (status, json.dumps(value), time.time(), author))
    if waiting:
        known = _known(queue, project)
        if set(waiting) & set(known["failing"]):return False
        if json.loads(_checked(queue, flow, "correction")[0]["payload"])["base"] != known["head"]:
            # Its checks could only run on the old code.
            _stop(queue, project, author, group, f"the {project.base} branch was moved by hand", counted=None)
            return False
        # The old results say nothing about the fix any more, so all of its checks start over.
        with queue.transaction():
            queue.recheck_locked([result["regression_task"], result["correction_task"]]);save(kept, status="validating")
        return True
    task, _, _ = _checked(queue, flow, variant);commit = json.loads(task["payload"])["base"]
    if who == "base" and variant != "correction":
        _start_over(queue, config, project, author, f"Not merged yet: {line('; '.join(r['title'] for r in group), 200)} Some checks fail on the {project.base} branch even without this fix: {listed}. "
                    "The fix waits until they pass there.", base=commit, failing=names)
        return False
    if who == "base":
        # From here the fix follows what is known about the base, whichever run that comes from.
        save({**kept, "base_failing": names});return False
    base_task, _, _ = _checked(queue, flow, "base")
    if not base_task:
        result["base_task"], _ = enqueue_validation(queue, config, project.name, commit, commit, approved, checks=names, priority=severity)
        save(result);return True
    if base_task["status"] == "superseded" or _older(queue, base_task, task):
        # An earlier fix asked the same question, or a base move that stopped halfway cancelled it.
        with queue.transaction():queue.recheck_locked([base_task["id"]])
        return True
    _stop(queue, project, author, group, f"it could not be established whether {project.base} itself fails these checks: {listed}", counted=False)
    return False


def _publish(queue, config, author, flow):
    from .correction import enroll_publication, publication_plan
    from .local_validation import read_receipt
    result = json.loads(flow["result"])
    task = queue.db.execute("SELECT payload,result FROM tasks WHERE id=?", (result["regression_task"],)).fetchone()
    checks = json.loads(task["result"])["local_validation"]["checks"]
    failed = [c for c in checks if c["status"] == "failed"]
    if repairs := _repairs(queue, author):
        plan = publication_plan(queue, config, author, regression_check=repairs[0], assertion_marker="The check fails on the unchanged base")
        return enroll_publication(queue, config, plan["plan"], plan["plan_digest"])
    if len(failed) != 1 or any(c["status"] not in ("passed", "failed") for c in checks):
        only = f" (only the quick checks ran: {', '.join(c['name'] for c in checks)})" if "checks" in json.loads(task["payload"]) else ""
        raise ValueError("The new test did not fail in exactly one check before the fix"+only)
    receipt = read_receipt(config.state/"validation", failed[0]["receipt"])
    marker = derive_marker((receipt or {}).get("output_tail"))
    if not marker:raise ValueError("The new test did not fail on a clear assertion before the fix")
    plan = publication_plan(queue, config, author, regression_check=failed[0]["name"], assertion_marker=marker)
    enroll_publication(queue, config, plan["plan"], plan["plan_digest"])


def _review_note(queue, author):
    """Why a separate reviewer stopped this work, and whether that is the owner's decision."""
    rows = queue.db.execute("""SELECT status,result,json_extract(payload,'$.kind') AS kind FROM tasks WHERE role='reviewer'
        AND json_extract(payload,'$.kind') IN ('proposal_review','integration_review') AND json_extract(payload,'$.author_task')=? ORDER BY id DESC""", (author,)).fetchall()
    for row in rows:
        report = json.loads(row["result"] or "{}")
        if "risk" not in report or _lacks_checks(report):continue
        owner = report["risk"] == "HIGH" or report.get("product_change") is True or report.get("decision") == "escalate" or report["status"] == "waiting_owner"
        reason = "; ".join(report["findings"]) or report["summary"]
        if owner or report["findings"] or report.get("decision", "merge") != "merge" or report["risk"] == "UNKNOWN":
            return f"the reviewer said: {reason}", owner
    return None, False


def _taken(queue, author):
    """The PR a person took over, from whichever stage recorded it. A stop halfway through ending the work keeps it."""
    for table in ("continuations", "publications", "integrations"):
        row = queue.db.execute(f"SELECT result FROM correction_{table} WHERE author_task=? AND status='blocked'", (author,)).fetchone()
        number = json.loads(row["result"] or "{}").get("taken") if row else None
        if number:return number
    return None


def _linked(queue, author):
    """Every task this fix still depends on."""
    ids = {author, *(r["id"] for r in queue.db.execute("SELECT id FROM tasks WHERE json_extract(payload,'$.author_task')=?", (author,)))}
    for table, names in (("correction_continuations", ("regression_task", "correction_task", "base_task")), ("correction_integrations", ("validation_task", "review_task", "base_task"))):
        row = queue.db.execute(f"SELECT result FROM {table} WHERE author_task=?", (author,)).fetchone()
        result = json.loads(row["result"] or "{}") if row else {}
        ids |= {result[n] for n in names if n in result}
    return sorted(ids)


def _interrupted(queue, ids):
    return [n for n in ids if queue.db.execute("SELECT status FROM tasks WHERE id=?", (n,)).fetchone()["status"] == "interrupted"]


def retry_interrupted(queue, config):
    """Continue work an ordinary stop cut short, a bounded number of times, before anything judges it."""
    for project in config.projects.values():
        try:
            if not policy(project):continue
        except (ValueError, OSError):continue  # Reported by the normal cycle.
        ids = [r["task"] for r in queue.db.execute("SELECT task FROM discovery_runs WHERE project=? AND ingested=0", (project.name,))]
        for r in queue.db.execute("SELECT DISTINCT author_task FROM discovered_findings WHERE project=? AND status='fixing'", (project.name,)).fetchall():
            ids += _linked(queue, r["author_task"])
        for n in _interrupted(queue, ids):
            # Every fresh look at the same checks has its own bounded retries.
            if queue.db.execute("""SELECT count(*) FROM events WHERE task_id=? AND kind='requeued' AND id>
                    (SELECT coalesce(max(id),0) FROM events WHERE task_id=? AND kind='rechecked')""", (n, n)).fetchone()[0] < MAX_RETRIES:
                try:queue.retry(n)
                except ValueError:continue  # Someone's own work now covers these files. This attempt ends uncounted.


def _current_plan(config, project):
    """The checks that count now. Nothing is judged while the private files disagree about them."""
    from .integration import project_policy
    from .local_validation import digest as plan_digest
    from .validation_queue import project_plan
    plan = plan_digest(project_plan(config, project))
    if project_policy(project)["validation_plan_digest"] != plan:raise ValueError("The integration policy names another validation plan than the configured one")
    return plan


def _track(queue, config, project, rules, checks):
    """Move each fix to its next stage. Returns whether a stage was newly enrolled."""
    from .correction import GitCleanupUnconfirmed, checks_running, enroll_integration, integration_plan
    rows = [dict(r) for r in queue.db.execute("SELECT * FROM discovered_findings WHERE project=? AND status='fixing' ORDER BY id", (project.name,))]
    progressed = False
    get = lambda table, author:queue.db.execute(f"SELECT * FROM {table} WHERE author_task=?", (author,)).fetchone()
    for author in sorted({r["author_task"] for r in rows}):
        group = [r for r in rows if r["author_task"] == author]
        task = queue.db.execute("SELECT * FROM tasks WHERE id=?", (author,)).fetchone()
        if task["status"] in LIVE:continue
        if task["status"] == "complete":
            _stop(queue, project, author, group, "the fixing agent found no change it could support", final=True);continue
        if task["status"] == "superseded" and (taken := _taken(queue, author)):
            with queue.transaction():_release(queue, project, group, f"{THEIRS}{taken}, so it is theirs now", final=True, counted=None)
            continue
        if task["status"] == "superseded":
            # The code moved before the fix ran. That is nobody's failed attempt.
            with queue.transaction():
                for r in group:queue.db.execute("UPDATE discovered_findings SET status='open',author_task=NULL,updated=? WHERE id=?", (time.time(), r["id"]))
            continue
        if task["status"] == "interrupted":
            _stop(queue, project, author, group, "an agent run kept being interrupted", counted=False);continue
        if task["status"] != "waiting_owner":
            _stop(queue, project, author, group, "the fixing agent did not finish");continue
        report = json.loads(task["result"]);claimed = claims(queue, author);done = claimed["addressed"]
        if not done:
            _stop(queue, project, author, group, "the fix did not include both a correction and a test for what it claimed");continue
        left = [r for r in group if r["id"] not in done]
        if left:
            # Left for later by the author, or claimed without its own fix and test. They stay queued.
            with queue.transaction():
                for r in left:queue.db.execute("UPDATE discovered_findings SET status='open',author_task=NULL,updated=? WHERE id=?", (time.time(), r["id"]))
            group = [r for r in group if r not in left]
        flow, publication, integration = (get("correction_"+t, author) for t in ("continuations", "publications", "integrations"))
        try:
            followed = _follow_plan(queue, config, project, author, group, flow, checks)
            if followed is not None:progressed |= followed;continue
            if _interrupted(queue, _linked(queue, author)):
                _stop(queue, project, author, group, "an agent or check run kept being interrupted", counted=False);continue
            blocked = [t for t in (flow, publication, integration) if t and t["status"] == "blocked"]
            if flow["status"] == "waiting_checks":
                if time.time()-flow["updated"] >= MAX_WAIT_DAYS*86400:
                    _stop(queue, project, author, group, f"{UNCHECKED} {MAX_WAIT_DAYS} days: {json.loads(flow['result'])['needs']}", final=True, counted=None)
            elif needs := _checks_needed(queue, author):
                _wait_for_checks(queue, config, project, author, group, needs)
            elif integration and json.loads(integration["result"] or "{}").get("merged_differently"):
                _merged_otherwise(queue, project, author, group, json.loads(publication["result"])["receipt"]["number"])
            elif blocked and _late_blame(queue, author):
                if not checks_running(queue, author):progressed |= _judge_checks(queue, config, project, author, group, integration, task["severity"], "validation")
            elif blocked:
                note, owner = _review_note(queue, author)
                reason = json.loads(blocked[-1]["result"] or "{}")
                taken = _taken(queue, author)
                if taken and not owner:
                    _stop(queue, project, author, group, f"{THEIRS}{taken}, so it is theirs now", final=True, counted=None);continue
                _stop(queue, project, author, group, note or line(reason.get("summary", "a check did not pass"), 300), owner=owner, counted=None if reason.get("moved") else not reason.get("unsent"))
            elif integration and integration["status"] == "integrated":
                number = json.loads(publication["result"])["receipt"]["number"];names = "; ".join(r["title"] for r in group)
                with queue.transaction():
                    for r in group:queue.db.execute("UPDATE discovered_findings SET status='merged',note='',updated=? WHERE id=?", (time.time(), r["id"]))
                    queue.control(f"faults:{project.name}", "[0, 0]")
                    title = f": {json.loads(publication['result'])['bundle']['plan']['title']}." if claimed["title"] else f". Fixed: {line(names, 300)}"
                    record(queue, project.name, f"Merged PR #{number}{title} What changed: {line(report['summary'], 200)} "
                           +(f"The {project.base} branch failed {', '.join(claimed['repairs'])} before and passes now" if claimed["repairs"] else "A new test failed before the fix and passes now")+", and two separate reviews agreed.", author_task=author)
            elif not publication and any(not r["owner_approved"] and _owned(rules, sorted(report["proposal"]["originals"]) if claimed["repairs"] else json.loads(r["data"])["paths"]) for r in group):
                _stop(queue, project, author, group, OWNED, owner=True)
            elif flow["status"] == "validation_finished" and not publication and not checks_running(queue, author):
                queued = _judge_checks(queue, config, project, author, group, flow, task["severity"])
                red = _checked(queue, flow, "regression")[1]
                if queued is None and any(red.get(n) not in BROKEN for n in claimed["repairs"]):
                    # The base passed them this time, so ask it again before anything else.
                    with queue.transaction():queue.recheck_locked([r["id"] for r in _base_checks(queue, config, project) if r["base"] == _known(queue, project)["head"] and set(json.loads(r["payload"])["checks"]) & set(claimed["repairs"]) and r["status"] not in LIVE])
                    _stop(queue, project, author, group, "the failing checks passed on the unchanged base this time", counted=False);progressed = True;continue
                if queued is None:_publish(queue, config, author, flow)
                progressed |= queued is not False
            elif publication and not integration:
                plan = integration_plan(queue, config, author, priority=task["severity"])
                enroll_integration(queue, config, plan["plan"], plan["plan_digest"]);progressed = True
        except GitCleanupUnconfirmed:raise
        except (ValueError, KeyError, TypeError, OSError) as error:
            # Changed checks are no failed attempt. The next pass starts this fix over.
            if _current_plan(config, project) != checks:progressed = True;continue
            _stop(queue, project, author, group, line(error, 200))
    return progressed


def _workflows_current(project, head):
    """Hosted workflows can spend money, so a changed one must be looked at first."""
    from .integration import project_policy, tree_entries, workflow_digest
    if workflow_digest(tree_entries(project, head)) != project_policy(project)["workflow_tree_digest"]:
        raise ValueError("The GitHub workflows changed since their spending review")


def resume_for_cycle(queue, config):
    """Clear an ordinary stop, such as a usage limit, once per daily cycle.

    A stop requested by a person, or one that may have left something running, stays.
    """
    if queue.control("paused") != "1" or "1" in (queue.control("recovery_pending"), queue.control("operator_paused")):return False
    starts = [cycle_start(rules) for p in config.projects.values() for rules in [policy(p)] if rules]
    if not starts or float(queue.control("autonomy_resumed") or 0) >= max(starts):return False
    reason = queue.control("pause_reason") or "unknown"
    queue.control("autonomy_resumed", str(max(starts)));queue.resume()
    for project in config.projects.values():
        if policy(project):record(queue, project.name, f"Started again after a stop: {line(reason, 200)}")
    return True


def _keep_timezone(queue, config):
    """Remember the first policy's timezone, because the log is also written where no policy is at hand."""
    for project in config.projects.values():
        try:rules = policy(project)
        except (ValueError, OSError):continue  # Reported by the normal cycle.
        if rules:return queue.control("log_timezone", rules["timezone"])


def advance_autonomy(queue, config):
    """Controller-only: turn standing rules into bounded queued work. Never calls a model itself."""
    from .correction import GitCleanupUnconfirmed
    from .runner import current_base
    if queue.control("paused") == "1" or not (config.live_proposals and config.local_validation_queue_enabled):return False
    progressed = False;_keep_timezone(queue, config)
    for project in config.projects.values():
        try:
            rules = policy(project)
            if not rules:continue
            head = current_base(project);checks = _current_plan(config, project);_learn(queue, config, project, head)
            progressed |= _track(queue, config, project, rules, checks)
            _ingest(queue, config, project, rules)
            _note_shortage(queue, config, project, rules);_workflows_current(project, head);_nightly(queue, config, project, rules, head)
            if _base_passes(queue, config, project, rules, head):
                _discover(queue, config, project, rules, head)
                _start_fix(queue, config, project, rules, head)
        except GitCleanupUnconfirmed:
            queue.pause("Autonomy inspection cleanup requires verification", recovery=True)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            # One project's bad policy or evidence never stops the others or the controller.
            note = f"autonomy:{project.name}";text = line(f"{type(error).__name__}: {error}", 200)
            if queue.control(note) != text:queue.control(note, text);record(queue, project.name, f"Paused looking for new work here: {text}")
        else:queue.control(f"autonomy:{project.name}", "ok")
        if queue.control("paused") == "1":break
    write_log(queue)
    return progressed
