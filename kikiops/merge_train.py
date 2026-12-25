"""Durable, operator-controlled integration reservations. No remote writes."""
from __future__ import annotations

from collections import Counter
import json
import time
from .config import REPO
from .github import SHA
from .issues import remote_base
from .review_evidence import read_pr, check_status
from .store import SEVERITY

# The same GitHub repository and target have one slot even when the local
# configuration has more than one alias. A reservation never expires by time.
SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_train (
    id INTEGER PRIMARY KEY,
    repository TEXT NOT NULL, target TEXT NOT NULL, pr INTEGER NOT NULL,
    head TEXT NOT NULL, base TEXT NOT NULL, severity TEXT NOT NULL,
    rank INTEGER NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL, updated REAL NOT NULL, outcome TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS train_one_active_pr
    ON merge_train(repository,target,pr) WHERE status IN ('queued','reserved');
CREATE UNIQUE INDEX IF NOT EXISTS train_one_reservation
    ON merge_train(repository,target) WHERE status='reserved';
CREATE TABLE IF NOT EXISTS integration_evidence (
    id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL, revision INTEGER NOT NULL,
    report TEXT NOT NULL, created REAL NOT NULL
);
"""


def lane(project):
    if not project.repository or not REPO.fullmatch(project.repository) or "reviewer" not in project.roles:
        raise ValueError("Allowlisted GitHub project with reviewer role required")
    return project.repository.lower(), project.base


def sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Full exact commit SHA required")
    return value


def result(**values):
    return {**values, "merge_authorized": False, "ci_triggered": False,
            "coordination_scope": "one private controller state directory"}


def observe(project, number, *, reader=read_pr, base_reader=remote_base):
    lane(project)
    if type(number) is not int or number < 1:
        raise ValueError("Positive PR number required")
    base = sha(base_reader(project))
    pr = reader(project, number)
    if (pr.get("number") != number or pr.get("baseRefName") != project.base
            or pr.get("state") not in ("OPEN", "MERGED", "CLOSED")):
        raise ValueError("Unexpected PR or target observation")
    head = sha(pr.get("headRefOid"))
    reported_base = sha(pr.get("baseRefOid"))
    if sha(base_reader(project)) != base:
        raise ValueError("Remote target moved during observation; no reservation change")
    counts = Counter(check_status(c) for c in (pr.get("statusCheckRollup") or []))
    candidate = (pr.get("potentialMergeCommit") or {}).get("oid")
    return {"head": head, "base": base, "reported_pr_base": reported_base,
            "state": pr["state"], "draft": pr.get("isDraft"),
            "reported_mergeable": pr.get("mergeable"), "reported_candidate": candidate,
            "reported_check_counts": dict(counts), "required_checks_verified": False}


def list_train(queue, project):
    repository, target = lane(project)
    rows = queue.db.execute("""SELECT * FROM merge_train WHERE repository=? AND target=?
        AND status IN ('queued','reserved') ORDER BY CASE status WHEN 'reserved' THEN 0 ELSE 1 END,rank,id""",
        (repository, target)).fetchall()
    return result(repository=repository, target=target, entries=[dict(r) for r in rows])


def ticket(queue, project, ticket_id):
    repository, target = lane(project)
    row = queue.db.execute("SELECT * FROM merge_train WHERE id=? AND repository=? AND target=?",
                           (ticket_id, repository, target)).fetchone()
    if not row:
        raise ValueError("Unknown integration ticket for this repository and target")
    return dict(row)


def same_revision(row, revision, statuses):
    if row["revision"] != revision or row["status"] not in statuses:
        raise ValueError("Integration ticket changed; inspect its current revision")


def enqueue(queue, project, number, head, priority, *, preflight_acknowledged=False,
            observer=observe):
    repository, target = lane(project)
    sha(head)
    if priority not in SEVERITY or preflight_acknowledged is not True:
        raise ValueError("Priority and explicit focused-preflight acknowledgment required")
    observation = observer(project, number)
    if observation["state"] != "OPEN" or observation["head"] != head:
        raise ValueError("Open PR with the exact prepared head required")
    base = sha(observation["base"])
    with queue.transaction():
        current = queue.db.execute("""SELECT * FROM merge_train WHERE repository=? AND target=?
            AND pr=? AND status IN ('queued','reserved')""", (repository, target, number)).fetchone()
        if current:
            if current["head"] != head or current["severity"] != priority:
                raise ValueError("Existing ticket differs; explicitly rebind or release it")
            return result(ticket=dict(current), already_recorded=True)
        now = time.time()
        cur = queue.db.execute("""INSERT INTO merge_train
            (repository,target,pr,head,base,severity,rank,status,created,updated)
            VALUES(?,?,?,?,?,?,?,'queued',?,?)""",
            (repository, target, number, head, base, priority, SEVERITY[priority], now, now))
        queue.event("integration_queued", f"Integration ticket {cur.lastrowid} queued")
        return result(ticket=ticket(queue, project, cur.lastrowid), already_recorded=False)


def reserve(queue, project, *, observer=observe):
    # Do not change existing reservations merely because another candidate is urgent.
    entries = list_train(queue, project)["entries"]
    if not entries:
        return result(status="empty")
    first = entries[0]
    if first["status"] == "reserved":
        return result(status="already_reserved", ticket=first)
    observation = observer(project, first["pr"])
    if observation["state"] != "OPEN" or observation["head"] != first["head"]:
        raise ValueError("Next ticket no longer matches open PR; release/re-enqueue explicitly")
    base = sha(observation["base"])
    with queue.transaction():
        # Recheck ordering and state after network reads; a concurrent operator
        # may have reserved a slot or added higher-priority work.
        current = list_train(queue, project)["entries"]
        if not current or current[0] != first:
            raise ValueError("Integration queue changed during observation; inspect it again")
        queue.db.execute("""UPDATE merge_train SET status='reserved',base=?,revision=revision+1,updated=?
                            WHERE id=?""", (base,time.time(),first["id"]))
        queue.event("integration_reserved", f"Integration ticket {first['id']} reserved")
        return result(status="reserved", ticket=ticket(queue,project,first["id"]))


def inspect_slot(queue, project, *, observer=observe):
    entries = list_train(queue, project)["entries"]
    if not entries or entries[0]["status"] != "reserved":
        return result(status="no_reservation")
    first = entries[0]
    observation = observer(project, first["pr"])
    if ticket(queue,project,first["id"]) != first:
        raise ValueError("Reservation changed during observation; inspect it again")
    current = (observation["state"] == "OPEN" and observation["head"] == first["head"]
               and observation["base"] == first["base"] and
               observation["reported_pr_base"] == first["base"])
    return result(status="current_observation" if current else "changed_requires_review",
                  ticket=first, observation=observation)


def assess_reserved(queue, project, ticket_id, revision, assessor, *, observer=observe):
    """Record advisory evidence only while the exact integration slot is current."""
    if any(type(value) is not int or value < 1 for value in (ticket_id,revision)):
        raise ValueError("Positive integration ticket and revision required")
    first=ticket(queue,project,ticket_id)
    same_revision(first,revision,("reserved",))
    before=observer(project,first["pr"])
    expected={"state":"OPEN","head":first["head"],"base":first["base"],
              "reported_pr_base":first["base"],"reported_candidate":sha(before.get("reported_candidate"))}
    if any(before.get(k)!=v for k,v in expected.items()):
        raise ValueError("Integration coordinates changed; inspect and rebind before assessment")
    # Do not hold SQLite's write lock across evidence/network reads. Ordinary
    # work can proceed; the transaction below rejects intervening slot changes.
    report=assessor(project,first["pr"])
    binding={"repository":project.repository,"pr":first["pr"],"head":first["head"],
             "base":first["base"],"candidate":expected["reported_candidate"]}
    if (not isinstance(report,dict) or any(type(report.get(k)) is not type(v) or report.get(k)!=v for k,v in binding.items())
            or report.get("merge_authorized") is not False
            or report.get("status") not in ("blocked","manual_review_required")):
        raise ValueError("Assessment does not match the reserved candidate or advisory contract")
    after=observer(project,first["pr"])
    if any(after.get(k)!=v for k,v in expected.items()):
        raise ValueError("Integration coordinates changed during assessment; evidence not recorded")
    recorded={**report,"integration_ticket":{"id":ticket_id,"revision":revision}}
    encoded=json.dumps(recorded,sort_keys=True,allow_nan=False)
    if len(encoded.encode())>256_000:
        raise ValueError("Integration evidence exceeds private record limit")
    with queue.transaction():
        if ticket(queue,project,ticket_id)!=first:
            raise ValueError("Integration reservation changed during assessment; evidence not recorded")
        cur=queue.db.execute("""INSERT INTO integration_evidence(ticket_id,revision,report,created)
            VALUES(?,?,?,?)""",(ticket_id,revision,encoded,time.time()))
        queue.event("integration_assessed",f"Ticket {ticket_id} revision {revision}: {report['status']}")
    return {**recorded,"integration_record_id":cur.lastrowid}


def evidence_history(queue, project, ticket_id):
    current=ticket(queue,project,ticket_id)
    rows=queue.db.execute("SELECT * FROM integration_evidence WHERE ticket_id=? ORDER BY id DESC LIMIT 20",
                          (ticket_id,)).fetchall()
    return result(ticket=current,historical_only=True,remote_state_checked=False,
                  records=[{**dict(row),"report":json.loads(row["report"])} for row in rows])


def rebind(queue, project, ticket_id, revision, head, base, *,
           acknowledge_invalidated=False, observer=observe):
    # Only a reviewer/operator can acknowledge that earlier base-sensitive
    # evidence is invalidated and pin the new exact coordinates. No CI starts.
    first = ticket(queue, project, ticket_id)
    same_revision(first, revision, ("reserved",))
    sha(head);sha(base)
    if acknowledge_invalidated is not True:
        raise ValueError("Explicit invalidated-evidence acknowledgment required")
    observation = observer(project, first["pr"])
    if observation["state"] != "OPEN" or observation["head"] != head or observation["base"] != base:
        raise ValueError("New exact open PR head and remote target required")
    if head == first["head"] and base == first["base"]:
        return result(status="unchanged", ticket=first)
    with queue.transaction():
        if ticket(queue,project,ticket_id) != first:
            raise ValueError("Reservation changed; inspect it again")
        from .integration import unclaimed
        unclaimed(queue,ticket_id)
        queue.db.execute("""UPDATE merge_train SET head=?,base=?,revision=revision+1,updated=?
                            WHERE id=?""", (head,base,time.time(),ticket_id))
        queue.event("integration_rebound", f"Ticket {ticket_id} rebound; revalidate applicable evidence")
        return result(status="rebound", ticket=ticket(queue,project,ticket_id))


def release(queue, project, ticket_id, revision, outcome, *, observer=observe):
    first = ticket(queue, project, ticket_id)
    same_revision(first, revision, ("queued","reserved"))
    if outcome not in ("merged","deferred","withdrawn","failed","preempted"):
        raise ValueError("Explicit integration disposition required")
    if outcome == "merged":
        if first["status"] != "reserved":
            raise ValueError("Only a reserved ticket can record a verified external merge")
        observation = observer(project, first["pr"])
        if observation["state"] != "MERGED" or observation["head"] != first["head"]:
            raise ValueError("External merge of reserved exact head not observed")
    with queue.transaction():
        if ticket(queue,project,ticket_id) != first:
            raise ValueError("Integration ticket changed; inspect it again")
        from .integration import unclaimed
        unclaimed(queue,ticket_id)
        queue.db.execute("""UPDATE merge_train SET status='released',outcome=?,revision=revision+1,updated=?
                            WHERE id=?""", (outcome,time.time(),ticket_id))
        queue.event("integration_released",f"Ticket {ticket_id} released: {outcome}")
        return result(status="released", ticket=ticket(queue,project,ticket_id))
