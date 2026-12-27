"""Fixed guest-side projection, sent over stdin to an existing Lima installation.

Reads use mode=ro. A separate authenticated request is required for any action.
Only selected fields cross the VM boundary. Never serialize a task wholesale.
"""
from contextlib import closing
import hashlib
import os
import json
from pathlib import Path
import sqlite3
import sys
import time

MAX_TASKS = 1000


def clean(value, limit=400):
    from kikiops.privacy import findings
    if not isinstance(value, str) or findings(value.encode("utf-8", errors="replace")):
        return ""
    return value[:limit]


def current_checks(state, project, payload, started, plan):
    """Use receipts only for this run of this candidate. No inference from an older run."""
    names = payload.get("checks")
    if not names and not payload.get("targeted") and payload.get("plan_digest") == plan.get("digest"):
        names = plan.get("names")
    results = {name: {"name": clean(name, 100), "status": "queued"} for name in (names or [])[:100]}
    from kikiops.config import read_private
    for path in (state / "validation").glob("*.json"):
        try:
            if path.stat().st_mtime < started:
                continue
            receipt = json.loads(read_private(path, 128_000))
            if not isinstance(receipt, dict) or receipt.get("project") != project:
                continue
            if any(not payload.get(k) or receipt.get(k) != payload[k] for k in ("candidate", "base", "plan_digest")):
                continue
            name = receipt.get("check")
            if not isinstance(name, str) or (names and name not in results) or receipt.get("started_at", 0) < started:
                continue
            if receipt.get("status") in ("passed", "failed", "running", "interrupted", "timeout", "blocked"):
                results[name] = {"name": clean(name, 100), "status": receipt["status"],
                                 "when": receipt.get("finished_at") or receipt["started_at"]}
        except (OSError, ValueError, TypeError):
            continue
    return list(results.values())[:100]


def held_revision(db, row):
    latest = db.execute("SELECT id,status,updated FROM tasks WHERE project=? AND json_extract(payload,'$.dashboard_finding')=? ORDER BY id DESC LIMIT 1",
                        (row["project"], row["id"])).fetchone()
    if latest and latest["status"] in ("ready", "running"):
        return None
    binding = [row[k] for k in ("project","id","digest","status","updated","author_task","note")]
    binding.append(list(latest) if latest else None)
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def snapshot(db, state, project, plan, selected):
    from kikiops import autonomy
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    now = time.time()
    control = dict(db.execute("""SELECT key,value FROM control WHERE key IN
        ('paused','operator_paused','recovery_pending','controller_observed_at','controller_state')"""))
    findings = [dict(row) for row in db.execute("""SELECT id,project,digest,title,source_task,author_task,status,note,updated,owner_approved,attempts,restarts,data
        FROM discovered_findings WHERE (? IS NULL OR project=?) ORDER BY (status='owner') DESC,updated DESC LIMIT ?""",
        (project, project, MAX_TASKS))]
    for finding in findings:
        if finding["status"] == "owner":
            finding["revision"] = held_revision(db, finding)
            finding["by_hand"] = finding["note"].startswith(autonomy.BY_HAND)
        if finding["status"] in ("open","fixing") or autonomy.gave_up(finding):
            finding["binding"] = held_revision(db, finding)
        finding["tries"] = finding.pop("attempts")
        del finding["digest"],finding["restarts"],finding["data"]
        finding["title"] = clean(finding["title"], 220)
        finding["note"] = clean(finding["note"])
    tasks = []
    for row in db.execute("""SELECT id,project,role,severity,title,status,created,updated,payload,result,
        (SELECT max(created) FROM events e WHERE e.task_id=t.id AND e.kind='started') started
        FROM tasks t WHERE (? IS NULL OR project=?) ORDER BY (status IN ('running','ready')) DESC,
        (id IN (SELECT source_task FROM discovered_findings WHERE project=? AND status='owner')) DESC,
        updated DESC,id DESC LIMIT ?""", (project, project, project, MAX_TASKS+1)):
        task = dict(row)
        payload = json.loads(task.pop("payload"))
        report = json.loads(task.pop("result") or "{}")
        kind = payload.get("kind", "other")
        correction = payload.get("correction") or {}
        task.update(title=clean(task["title"], 220), kind=kind, has_report=bool(report),
                    author=correction.get("author_task") or payload.get("author_task"),
                    variant=correction.get("variant"))
        if kind == "manual" and payload.get("dashboard_finding"):
            task.update(rework=payload["dashboard_finding"], feedback=clean(payload.get("feedback")))
        if kind == "defect_proposal" and payload.get("defect", {}).get("evidence", {}).get("expected"):
            from kikiops.autonomy import finding_ids
            task["offered"] = finding_ids(payload["defect"])[:4]
        if kind == "local_validation":
            task["checks"] = [{"name": clean(c.get("name"), 100), "status": c.get("status"),
                               "cached": bool(c.get("cached")), "when": c.get("finished_at")}
                              for c in report.get("local_validation", {}).get("checks", [])[:100]]
            if task["status"] == "running" and task["started"]:
                task["checks"] = current_checks(state, project, payload, task["started"], plan)
        if selected and project and report.get("proposal") and kind in ("proposal","defect_proposal"):
            task["patch"] = report["proposal"].get("digest")
        if selected and project and report:
            task["summary"] = clean(report.get("summary"), 700)
            if kind != "defect_proposal":
                task["next"] = clean(report.get("next_step"))
            task["findings"] = [clean(v) for v in (report.get("findings") or [])[:4]]
        tasks.append(task)
    links = [dict(row) for row in db.execute("""SELECT t.id author, c.status continuation,
        json_extract(c.result,'$.base_failing') base_failing,json_extract(c.result,'$.needs') needs,
        p.status publication,json_extract(p.result,'$.receipt.number') pr,p.updated published,
        i.status integration,i.updated integrated,json_extract(i.result,'$.validation_task') validation
        FROM tasks t JOIN correction_continuations c ON c.author_task=t.id
        LEFT JOIN correction_publications p ON p.author_task=t.id
        LEFT JOIN correction_integrations i ON i.author_task=t.id
        WHERE (? IS NULL OR t.project=?) ORDER BY t.updated DESC LIMIT ?""", (project, project, MAX_TASKS))]
    for link in links:
        link.update(base_failing=[clean(name, 100) for name in json.loads(link["base_failing"] or "[]")[:20]],
                    needs=clean(link["needs"] or ""))
    events = [dict(row) for row in db.execute("""SELECT e.id,task_id,e.kind,e.created FROM events e
        JOIN tasks t ON t.id=e.task_id WHERE (? IS NULL OR t.project=?) AND (e.task_id=? OR e.id IN
        (SELECT id FROM events ORDER BY id DESC LIMIT 100)) ORDER BY e.id DESC LIMIT 200""", (project, project, selected))]
    usage = [db.execute(f"SELECT count(*) FROM {table} WHERE started>?", (now-86400,)).fetchone()[0]
             for table in ("usage", "local_usage")]
    train = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_train'").fetchone():
        train = [dict(r) for r in db.execute("""SELECT id,repository,target,pr,severity,status,updated
            FROM merge_train WHERE status IN ('queued','reserved')
            ORDER BY CASE status WHEN 'reserved' THEN 0 ELSE 1 END,rank,id LIMIT 201""")]
    changes = [dict(r) for r in db.execute("""SELECT project,created,text,author_task FROM change_log
        WHERE (? IS NULL OR project=?) ORDER BY id DESC LIMIT 50""", (project, project))]
    return dict(train=train, changes=changes, tasks=tasks[:MAX_TASKS], truncated=len(tasks)>MAX_TASKS, findings=findings,
                links=links, events=events, control=control, usage=usage)


def answer(queue, project, finding, action, revision, feedback):
    """The caller holds the controller lock. A new opinion grants no authority."""
    from kikiops import autonomy
    from kikiops.runner import current_base
    if (type(finding) is not int or finding <= 0 or action not in ("approve", "deny", "drop")
            or not isinstance(revision, str) or not isinstance(feedback, str) or len(feedback)>1000
            or (action=="approve" and feedback)):
        raise ValueError("Invalid owner decision")
    if clean(feedback, 1000) != feedback:
        return "withheld"
    row = queue.db.execute("SELECT * FROM discovered_findings WHERE project=? AND id=? AND status='owner'",
                           (project.name, finding)).fetchone()
    if not row or held_revision(queue.db, row) != revision:
        return False
    if action == "approve":
        if row["note"].startswith(autonomy.BY_HAND):
            return False
        autonomy.decide(queue, project, finding, True)
        return True
    reason = autonomy.line(feedback, 400)
    if action == "drop":
        autonomy.decide(queue, project, finding, False)
        if reason:
            with queue.transaction():
                autonomy.record(queue, project.name, f"Dropped finding {finding}. {reason}")
            autonomy.write_log(queue)
        return True
    data = json.loads(row["data"])
    payload = {"kind":"manual", "head":current_base(project), "dashboard_finding":finding,
               "feedback":reason, "previous":autonomy.line(row["note"], 400),
               "paths":data["paths"], "evidence":data["evidence"]}
    with queue.transaction():
        task, new = queue._enqueue_locked(project.name, row["role"], "reassess:"+revision, row["severity"],
            "Reassess this held finding and propose a revised recommendation with evidence. "+row["title"], payload)
        if not new:
            return False
        queue.event("rework_requested", "Owner requested another recommendation", task)
        autonomy.record(queue, project.name, f"Requested a new recommendation on finding {finding}. {reason}")
    autonomy.write_log(queue)
    return True


def end_pause(queue):
    """The owner says go on. Only an interrupted step still has to be checked first. Limits apply when a run is claimed."""
    queue.control("operator_paused", "0")
    if queue.control("paused") == "1" and queue.control("recovery_pending") != "1":
        queue.resume()


def waits(config, target):
    """The rules' own answer to what each finding waits for. Opens the queue read-only."""
    from types import SimpleNamespace
    from kikiops import autonomy
    from kikiops.store import Queue
    with closing(sqlite3.connect((config.state / "queue.sqlite").as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        def control(key):
            row = db.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None
        queue = SimpleNamespace(db=db, control=control)
        queue.allowance_free_at = lambda table, limit: Queue.allowance_free_at(queue, table, limit)
        try:
            return autonomy.outlook(queue, config, target)
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error):  # Also a queue that no newer version opened yet.
            return {}


def handle(config, target, request):
    from kikiops.autopilot import session_running
    from kikiops.local_validation import required_checks
    from kikiops.store import controller_lock, Queue
    from kikiops.validation_queue import project_plan, digest
    action = request["action"]
    if action == "patch":
        from kikiops.privacy import findings
        from kikiops.proposal import load_verified
        with closing(sqlite3.connect((config.state / "queue.sqlite").as_uri()+"?mode=ro", uri=True)) as db:
            row = db.execute("""SELECT result FROM tasks WHERE project=? AND id=? AND
                json_extract(payload,'$.kind') IN ('proposal','defect_proposal')""",
                (target.name, request["selected"])).fetchone()
        manifest = json.loads(row[0] or "{}").get("proposal") if row else None
        if not manifest or manifest.get("author_task") != request["selected"]:
            return None
        patch = load_verified(config.state, manifest, target.name)
        if findings(patch) or findings(b"\n".join(line[1:] for line in patch.splitlines())):
            return None
        return dict(text=patch.decode(), digest=manifest["digest"])
    if action == "status":
        checks = {}
        try:
            validation = project_plan(config, target)
            checks = {"names": [c["name"] for c in required_checks(validation)], "digest": digest(validation)}
        except (ValueError, OSError):
            pass
        view = read(config.state, target.name, checks, request["selected"])
        view["limits"] = [config.daily_max_jobs, config.daily_max_local_jobs]
        view["waits"] = waits(config, target)
        return view
    if len(config.projects) != 1:
        raise ValueError("Controls require a dedicated project")
    with closing(Queue(config.state)) as queue:
        if action == "stop":
            # With nothing to stop, the owner's pause would only keep the next scheduled run from working.
            if request.get("cycle") or session_running(config):
                queue.pause("Operator requested pause after active task", operator=True)
            return True
        if action in ("continue", "retry"):
            from kikiops import autonomy
            row = queue.db.execute("SELECT * FROM discovered_findings WHERE project=? AND id=?", (target.name, request["finding"])).fetchone()
            if not row or held_revision(queue.db, row) != request["revision"] or request["feedback"]:
                return False
            if not autonomy.put_first(queue, target, row["id"], again=action=="retry"):
                return False
            autonomy.write_log(queue)
            if not session_running(config):
                with controller_lock(config.state, wait=2):
                    end_pause(queue)
            return True
        if action == "search":
            from kikiops import autonomy
            if not autonomy.choose_search(queue, target, request["role"], request["area"], request["revision"]):
                return False
            autonomy.write_log(queue)
            return True
        with controller_lock(config.state):
            if action == "recover":
                from kikiops.controller import check_and_continue
                return check_and_continue(queue, config)
            if action == "start":
                end_pause(queue)
                return True
            applied = answer(queue, target, request["finding"], action, request["revision"], request["feedback"])
            return "held" if applied is True and queue.control("paused") == "1" else applied


def read(state, project=None, plan=None, selected=0):
    from types import SimpleNamespace
    from kikiops.autopilot import session_running
    # Recorded states outlive a crash. Only a held controller lock proves a live session.
    alive = (state / "controller.lock").exists() and session_running(SimpleNamespace(state=state))
    with closing(sqlite3.connect((state / "queue.sqlite").as_uri()+"?mode=ro", uri=True, timeout=2)) as connection:
        return dict(snapshot(connection, state, project, plan or {}, selected), alive=alive)


if __name__ == "__main__":
    from kikiops.config import load
    os.umask(0o077)
    config = load(Path(sys.argv[1]))
    target = config.projects[sys.argv[2]]
    request = json.loads(sys.stdin.buffer.read(8193))
    with closing(sqlite3.connect((config.state / "queue.sqlite").as_uri()+"?mode=ro", uri=True)) as db:
        stored = db.execute("SELECT value FROM control WHERE key='controller_id'").fetchone()
        if not stored or stored[0] != request.pop("controller"):
            raise ValueError("Controller enrollment mismatch")
    encoded = json.dumps(handle(config, target, request), allow_nan=False, separators=(",", ":"))
    if len(encoded) > 4_000_000:
        raise ValueError("Dashboard snapshot exceeds the display limit")
    print(encoded)
