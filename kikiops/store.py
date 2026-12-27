from __future__ import annotations
import json
import os
import sqlite3
import stat
import time
import uuid
import hashlib
from contextlib import contextmanager
from pathlib import Path
import fcntl
from .host_security import boot_id

STATES = ("ready", "running", "waiting_ci", "waiting_owner", "complete", "failed", "interrupted", "superseded")
SEVERITY = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

def task_input_digest(task):
    value={key:task[key] for key in ("id","project","role","title")}
    value["payload"]=json.loads(task["payload"])
    encoded=json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


class Queue:
    def __init__(self, state: Path):
        private_state(state)
        self.state = state
        dbpath=state/"queue.sqlite"
        for path in (dbpath,state/"queue.sqlite-wal",state/"queue.sqlite-shm",state/"queue.sqlite-journal"):
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid!=os.getuid() or path.stat().st_nlink!=1 or path.stat().st_mode&0o077)):
                raise ValueError("Queue files must be private regular files")
        try:
            fd=os.open(dbpath,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            os.close(fd)
        except FileExistsError:
            pass
        self.db = sqlite3.connect(dbpath, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS tasks (
          id INTEGER PRIMARY KEY, project TEXT NOT NULL, role TEXT NOT NULL,
          dedupe TEXT NOT NULL, severity TEXT NOT NULL, rank INTEGER NOT NULL,
          title TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
          result TEXT, created REAL NOT NULL, updated REAL NOT NULL,
          UNIQUE(project, dedupe)
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY, task_id INTEGER, kind TEXT NOT NULL,
          message TEXT NOT NULL, created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS usage (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, started REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS usage_started ON usage(started);
        CREATE TABLE IF NOT EXISTS local_usage (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, started REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS local_usage_started ON local_usage(started);
        CREATE TABLE IF NOT EXISTS local_review_handoffs (
          review_task_id INTEGER PRIMARY KEY, validation_task_id INTEGER NOT NULL,
          prior_result TEXT NOT NULL, created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS correction_continuations (
          author_task INTEGER PRIMARY KEY, approval TEXT NOT NULL, status TEXT NOT NULL,
          result TEXT, updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS correction_publications (
          author_task INTEGER PRIMARY KEY, approval TEXT NOT NULL, status TEXT NOT NULL,
          result TEXT, updated REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS finding_corrections (
          source_task INTEGER NOT NULL, finding_digest TEXT NOT NULL, head TEXT NOT NULL,
          approval TEXT NOT NULL, author_task INTEGER NOT NULL UNIQUE, created REAL NOT NULL,
          PRIMARY KEY(source_task,finding_digest,head)
        );
        CREATE TABLE IF NOT EXISTS control (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS executions (
          id TEXT PRIMARY KEY, task_id INTEGER NOT NULL, provider TEXT,
          started REAL NOT NULL, finished REAL, status TEXT NOT NULL, input_digest TEXT NOT NULL, result_digest TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS execution_one_running
          ON executions(task_id) WHERE status='running';
        CREATE TABLE IF NOT EXISTS discovery_runs (
          task INTEGER PRIMARY KEY, project TEXT NOT NULL, area TEXT NOT NULL, role TEXT NOT NULL,
          head TEXT NOT NULL, created REAL NOT NULL, ingested INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS discovery_contents (task INTEGER PRIMARY KEY, content TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS discovered_findings (
          id INTEGER PRIMARY KEY, project TEXT NOT NULL, source_task INTEGER NOT NULL, role TEXT NOT NULL,
          digest TEXT NOT NULL, title TEXT NOT NULL, severity TEXT NOT NULL, data TEXT NOT NULL,
          status TEXT NOT NULL, note TEXT NOT NULL, attempts INTEGER NOT NULL, author_task INTEGER,
          owner_approved INTEGER NOT NULL DEFAULT 0, restarts INTEGER NOT NULL DEFAULT 0,
          created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(project,digest)
        );
        CREATE TABLE IF NOT EXISTS abandoned_publications (
          project TEXT NOT NULL, pr INTEGER NOT NULL, author_task INTEGER NOT NULL, head TEXT NOT NULL,
          offered REAL NOT NULL, closed REAL, PRIMARY KEY(project,pr)
        );
        CREATE TABLE IF NOT EXISTS moved_fixes (author_task INTEGER PRIMARY KEY, base TEXT NOT NULL, moved REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS change_log (
          id INTEGER PRIMARY KEY, project TEXT NOT NULL, created REAL NOT NULL, text TEXT NOT NULL, author_task INTEGER
        );
        CREATE TABLE IF NOT EXISTS correction_integrations (
          author_task INTEGER PRIMARY KEY, approval TEXT NOT NULL, status TEXT NOT NULL,
          result TEXT, updated REAL NOT NULL
        );
        """)
        os.chmod(state / "queue.sqlite", 0o600)
        with self.transaction():
            if self.control("controller_id") is None:
                self.control("controller_id",str(uuid.uuid4()))

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def event(self, kind, message, task_id=None):
        self.db.execute("INSERT INTO events(task_id,kind,message,created) VALUES(?,?,?,?)",
                        (task_id, kind, message, time.time()))

    def _check_proposal_overlap(self,project,payload,exclude=None):
        if not isinstance(payload,dict) or payload.get("kind") not in ("proposal","defect_proposal"):return
        # A repair of the base goes first. Once it is merged, unfinished work on the same files returns to the queue.
        repair=lambda value:value.get("kind")=="defect_proposal" and value["defect"]["evidence"]["evidence_type"]=="failing_checks"
        if repair(payload):return
        # Same-base scoped edits must not compete. Different projects and
        # non-overlapping files continue independently.
        from .proposal import check_scope
        paths={p.casefold() for p in check_scope(payload.get("paths"))}
        candidates=self.db.execute("""SELECT id,payload FROM tasks WHERE project=? AND status IN
            ('ready','running','waiting_owner') AND json_extract(payload,'$.kind') IN ('proposal','defect_proposal')""",(project,))
        for row in candidates:
            if row["id"]==exclude:continue
            prior=json.loads(row["payload"])
            if not repair(prior) and prior.get("head")==payload.get("head") and paths&{p.casefold() for p in check_scope(prior.get("paths"))}:
                raise ValueError(f"Overlapping unresolved proposal task #{row['id']}; review or withdraw it first")

    def enqueue(self, project, role, key, severity, title, payload, *, revive_unstarted=False):
        with self.transaction():
            return self._enqueue_locked(project,role,key,severity,title,payload,revive_unstarted=revive_unstarted)

    def _enqueue_locked(self, project, role, key, severity, title, payload, *, revive_unstarted=False):
        # The caller holds one transaction, so related admissions commit together.
        if severity not in SEVERITY or not key or not title:
            raise ValueError("Invalid task")
        now = time.time()
        if not self.db.execute("SELECT id FROM tasks WHERE project=? AND dedupe=?",(project,key)).fetchone():
            self._check_proposal_overlap(project,payload)
        cur = self.db.execute("""INSERT OR IGNORE INTO tasks(project,role,dedupe,severity,rank,title,payload,status,created,updated)
            VALUES(?,?,?,?,?,?,?,'ready',?,?)""",
            (project, role, key, severity, SEVERITY[severity], title, json.dumps(payload), now, now))
        row = self.db.execute("SELECT id FROM tasks WHERE project=? AND dedupe=?", (project,key)).fetchone()
        if cur.rowcount:
            self.event("queued", title, row["id"])
            return row["id"], True
        if revive_unstarted:
            # Only rediscovered evidence that never began dispatch may be revived.
            # Completed, failed, interrupted and previously reviewed jobs stay deduped.
            revived=self.db.execute("""UPDATE tasks SET status='ready',updated=?,
                role=?,severity=?,rank=?,title=?,payload=?
                WHERE id=? AND status='superseded' AND result IS NULL
                AND NOT EXISTS(SELECT 1 FROM events WHERE task_id=tasks.id AND kind='started')""",
                (now,role,severity,SEVERITY[severity],title,json.dumps(payload),row["id"]))
            if revived.rowcount:
                self.event("requeued","Previously unstarted evidence is current again",row["id"])
                return row["id"],True
        return row["id"],False

    def control(self, key, value=None):
        if value is not None:
            self.db.execute("INSERT INTO control VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, str(value)))
        row = self.db.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def pause(self, reason, *, recovery=False, operator=False, boot=None):
        with self.transaction():
            # A person's pause outlives any later automatic one; only resume clears it.
            if operator:self.control("operator_paused","1")
            self._pause_locked(reason,recovery=recovery,boot=boot)

    def _pause_locked(self, reason, *, recovery=False, boot=None):
        if recovery:
            # What may still run belongs to one start of the machine. Unless told otherwise, to this one.
            boots=json.loads(self.control("recovery_boots") or "[]") if self.control("recovery_pending")=="1" else []
            self.control("recovery_boots",json.dumps([*boots,boot_id() if boot is None else boot]))
            self.control("recovery_pending","1")
        # Preserve the more serious crash gate across subsequent pauses.
        if self.control("recovery_pending")=="1":
            reason="Previous execution interrupted by unexpected controller exit; verify cleanup"
        self.control("pause_reason",reason)
        self.control("paused","1")
        self.event("paused",reason)

    def resume(self, *, acknowledge_recovery=False):
        with self.transaction():
            if self.control("recovery_pending")=="1" and not acknowledge_recovery:
                raise ValueError("Inspect abandoned workers/containers and acknowledge recovery before resuming")
            if acknowledge_recovery:
                rows=self.db.execute("SELECT author_task,result FROM correction_continuations WHERE status='inspection_interrupted'").fetchall()
                for row in rows:
                    result=json.loads(row["result"]);status=result.pop("resume_status")
                    if status not in ("enrolled","prepared","validating","preparing"):
                        raise ValueError("Invalid interrupted correction inspection")
                    self.db.execute("UPDATE correction_continuations SET status=?,result=?,updated=? WHERE author_task=?",
                                    (status,json.dumps(result),time.time(),row["author_task"]))
                    self.event("correction_continuation","Inspection cleanup acknowledged; recheck exact approval",row["author_task"])
                rows=self.db.execute("SELECT author_task,result FROM correction_publications WHERE status='inspection_interrupted'").fetchall()
                for row in rows:
                    result=json.loads(row["result"]);status=result.pop("resume_status")
                    if status not in ("enrolled","ready"):
                        raise ValueError("Invalid interrupted publication inspection")
                    self.db.execute("UPDATE correction_publications SET status=?,result=?,updated=? WHERE author_task=?",
                                    (status,json.dumps(result),time.time(),row["author_task"]))
                    self.event("correction_publication","Inspection cleanup acknowledged; recheck publication evidence",row["author_task"])
                rows=self.db.execute("SELECT author_task,result FROM correction_integrations WHERE status='inspection_interrupted'").fetchall()
                for row in rows:
                    result=json.loads(row["result"]);status=result.pop("resume_status")
                    if status not in ("enrolled","waiting_lane","validating","reviewing"):
                        raise ValueError("Invalid interrupted integration inspection")
                    self.db.execute("UPDATE correction_integrations SET status=?,result=?,updated=? WHERE author_task=?",
                                    (status,json.dumps(result),time.time(),row["author_task"]))
                    self.event("correction_integration","Inspection cleanup acknowledged; recheck exact candidate",row["author_task"])
            self.control("recovery_pending","0")
            self.control("operator_paused","0")
            self.control("pause_reason","")
            self.control("paused","0")

    def usage_count(self, now=None):
        now = time.time() if now is None else now
        return self.db.execute("SELECT count(*) FROM usage WHERE started > ?", (now-86400,)).fetchone()[0]

    def local_usage_count(self, now=None):
        now = time.time() if now is None else now
        return self.db.execute("SELECT count(*) FROM local_usage WHERE started > ?",(now-86400,)).fetchone()[0]

    def allowance_free_at(self, table, limit, now=None):
        """When the rolling day has room for another run, or None if it has now. Counts exactly what `claim` counts."""
        now = time.time() if now is None else now
        rows = self.db.execute(f"SELECT started FROM {table} WHERE started > ? ORDER BY started DESC LIMIT ?", (now-86400,limit)).fetchall()
        return rows[-1]["started"]+86400 if len(rows) >= limit else None

    def local_ready_count(self):
        return self.db.execute("SELECT count(*) FROM tasks WHERE status='ready' AND json_extract(payload,'$.kind')='local_validation'").fetchone()[0]

    def next_model_task(self):
        """The agent run that `claim` would take next."""
        row = self.db.execute("""SELECT * FROM tasks WHERE status='ready' AND COALESCE(json_extract(payload,'$.kind'),'')!='local_validation'
            ORDER BY rank,id LIMIT 1""").fetchone()
        return dict(row) if row else None

    def claim(self, daily_limit=None, *, local_limit=None, model_allowed=True):
        with self.transaction():
            if self.control("paused") == "1":
                return None
            local_allowed=local_limit is not None and self.local_usage_count()<local_limit
            # A configured model allowance gates only model reservations. Filter
            # before priority selection so a capped high-priority author cannot
            # hold independently approved local validation work.
            model_allowed=model_allowed and (daily_limit is None or self.usage_count()<daily_limit)
            row = self.db.execute("""SELECT * FROM tasks WHERE status='ready' AND
                    ((COALESCE(json_extract(payload,'$.kind'),'')='local_validation' AND ?)
                     OR (COALESCE(json_extract(payload,'$.kind'),'')!='local_validation' AND ?))
                    ORDER BY rank,id LIMIT 1""",(local_allowed,model_allowed)).fetchone()
            if row:
                self.db.execute("UPDATE tasks SET status='running',updated=? WHERE id=?", (time.time(),row["id"]))
                self.control("task_boot",boot_id())
                payload=json.loads(row["payload"])
                if isinstance(payload,dict) and payload.get("kind")=="local_validation":
                    self.db.execute("INSERT INTO local_usage(task_id,started) VALUES(?,?)",(row["id"],time.time()))
                execution_id=None
                if not (isinstance(payload,dict) and payload.get("kind")=="local_validation") and daily_limit is not None:
                    self.db.execute("INSERT INTO usage(task_id,started) VALUES(?,?)", (row["id"],time.time()))
                    execution_id=str(uuid.uuid4())
                    self.db.execute("INSERT INTO executions(id,task_id,started,status,input_digest) VALUES(?,?,?,'running',?)",
                                    (execution_id,row["id"],time.time(),task_input_digest(dict(row))))
                self.event("started", row["title"], row["id"])
                return {**dict(row),**({"execution_id":execution_id} if execution_id else {})}
        return None

    def record_provider(self, task, provider):
        from .config import PROVIDERS
        if provider not in PROVIDERS or not task.get("execution_id"):
            raise ValueError("Controller-issued live execution and registered provider required")
        with self.transaction():
            cur=self.db.execute("""UPDATE executions SET provider=? WHERE id=? AND task_id=?
                AND status='running' AND provider IS NULL
                AND EXISTS(SELECT 1 FROM tasks WHERE id=? AND status='running')""",
                (provider,task["execution_id"],task["id"],task["id"]))
            if cur.rowcount!=1:raise ValueError("Live execution provider already bound or task changed")
            self.event("provider_selected",provider,task["id"])

    def _finish_execution(self, task_id, status, result):
        # Called in the same transaction as the task result. Terminal execution
        # records never change on retry; each dispatch receives a new identity.
        encoded=json.dumps(result,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()
        self.db.execute("""UPDATE executions SET status=?,finished=?,result_digest=?
            WHERE task_id=? AND status='running'""",
            (status,time.time(),hashlib.sha256(encoded).hexdigest(),task_id))

    def finish(self, task_id, status, result, *, pause_reason=None, recovery=False):
        if status not in STATES or status in ("ready","running"):
            raise ValueError("Invalid terminal or waiting state")
        with self.transaction():
            cur = self.db.execute("UPDATE tasks SET status=?,result=?,updated=? WHERE id=? AND status='running'",
                                  (status,json.dumps(result),time.time(),task_id))
            if cur.rowcount != 1:
                raise RuntimeError("Task no longer running")
            self._finish_execution(task_id,status,result)
            self.event(status, str(result.get("summary",""))[:500],task_id)
            if pause_reason is not None:self._pause_locked(pause_reason,recovery=recovery)

    def finish_proposal(self, task_id, report, manifest):
        """Atomically record a proposal and queue its separate reviewer task."""
        with self.transaction():
            row = self.db.execute("SELECT * FROM tasks WHERE id=? AND status='running'", (task_id,)).fetchone()
            if not row or row["role"] == "reviewer":
                raise ValueError("Only running implementation tasks can hand off proposals")
            source=json.loads(row["payload"])
            if (source.get("kind") not in ("proposal","defect_proposal") or manifest.get("project")!=row["project"]
                    or manifest.get("author_task")!=task_id or manifest.get("head")!=source.get("head")
                    or sorted(manifest.get("paths",[]))!=sorted(source.get("paths",[]))
                    or ("defect" in manifest)!=(source["kind"]=="defect_proposal")
                    or manifest.get("defect")!=source.get("defect")):
                raise ValueError("Proposal output does not match exact authorized task")
            now = time.time()
            result = {**report, "proposal": manifest}
            self._finish_execution(task_id,"waiting_owner",result)
            self.db.execute("UPDATE tasks SET status='waiting_owner',result=?,updated=? WHERE id=?",
                            (json.dumps(result),now,task_id))
            key = "proposal-review:" + str(task_id) + ":" + manifest["digest"]
            payload = {"kind":"proposal_review", "proposal":manifest, "author_task":task_id}
            cur = self.db.execute("""INSERT OR IGNORE INTO tasks
                (project,role,dedupe,severity,rank,title,payload,status,created,updated)
                VALUES(?, 'reviewer', ?, ?, ?, ?, ?, 'ready', ?, ?)""",
                (row["project"],key,row["severity"],row["rank"],
                 f"Review proposal from task #{task_id}",json.dumps(payload),now,now))
            self.event("waiting_owner", "Patch prepared; no source or remote mutation",task_id)
            if cur.rowcount:
                self.event("queued","Independent review of exact patch queued",cur.lastrowid)

    def finish_local_validation(self,task_id,report):
        """Record local outcome and optionally wake exactly one linked waiting review."""
        with self.transaction():
            row=self.db.execute("SELECT * FROM tasks WHERE id=? AND status='running'",(task_id,)).fetchone()
            if not row or row["role"]!="reviewer":
                raise ValueError("Local validation task no longer running")
            payload=json.loads(row["payload"])
            if (payload.get("kind")!="local_validation" or report.get("project")!=row["project"]
                    or report.get("candidate")!=payload.get("candidate") or report.get("base")!=payload.get("base")
                    or report.get("plan_digest")!=payload.get("plan_digest")
                    or report.get("status") not in ("full_passed","targeted_passed","incomplete")
                    or report.get("evidence_only") is not False or report.get("merge_authorized") is not False or report.get("github_checks_verified") is not False):
                raise ValueError("Local validation result does not match queued approval")
            passed=report["status"] in ("full_passed","targeted_passed")
            status="complete" if passed else "waiting_owner"
            summary={"full_passed":"Configured full local suite passed; not merge or CI authorization",
                     "targeted_passed":"Selected local checks passed; full coverage not established",
                     "incomplete":"Local validation incomplete; inspect private receipts"}[report["status"]]
            self.db.execute("UPDATE tasks SET status=?,result=?,updated=? WHERE id=?",
                            (status,json.dumps({"summary":summary,"local_validation":report}),time.time(),task_id))
            self.event(status,summary,task_id)
            link=payload.get("review_task")
            if (not link or report["status"]!="full_passed" or report.get("mode")!="full"
                    or report.get("includes_supplied_base") is not True or payload.get("base") is None):
                return
            target=self.db.execute("SELECT * FROM tasks WHERE id=? AND project=? AND role='reviewer' AND status='waiting_ci'",
                                   (link,row["project"])).fetchone()
            if not target or not target["result"]:return
            previous=json.loads(target["result"]);pr=json.loads(target["payload"])
            evidence=pr.get("evidence",{})
            if (pr.get("kind")!="pr" or evidence.get("headRefOid")!=payload["candidate"]
                    or evidence.get("baseRefOid")!=payload["base"] or previous.get("risk")=="HIGH"):
                return
            # Preserve the previous private review verbatim and wake once per PR evidence task.
            handoff=self.db.execute("INSERT OR IGNORE INTO local_review_handoffs VALUES(?,?,?,?)",
                                    (link,task_id,target["result"],time.time()))
            if handoff.rowcount:
                self.db.execute("UPDATE tasks SET status='ready',result=NULL,updated=? WHERE id=? AND status='waiting_ci'",
                                (time.time(),link))
                self.event("requeued","Explicitly linked full local evidence available; independent review once, no merge permission",link)

    def recover(self):
        with self.transaction():
            rows = self.db.execute("""SELECT id,
                EXISTS(SELECT 1 FROM usage WHERE task_id=tasks.id)
                OR EXISTS(SELECT 1 FROM local_usage WHERE task_id=tasks.id) AS reserved
                FROM tasks WHERE status='running'""").fetchall()
            for row in rows:
                self.db.execute("UPDATE tasks SET status='interrupted',updated=? WHERE id=?", (time.time(),row["id"]))
                self.event("interrupted","Previous controller exited; explicit retry required.",row["id"])
                self._finish_execution(row["id"],"interrupted",{"summary":"Controller exited before result"})
            if any(row["reserved"] for row in rows):
                # A SIGKILL or OS crash may leave an external CLI or container
                # alive. Never silently start another paid-capable execution.
                self._pause_locked("Unconfirmed abandoned execution",recovery=True,boot=self.control("task_boot") or "")
            return len(rows)

    def withdraw_proposal(self,task_id,by="Owner"):
        """End unresolved work; preserve the patch and completed review history."""
        with self.transaction():
            row=self.db.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
            if (not row or row["status"] not in ("ready","waiting_owner","failed","interrupted")
                    or json.loads(row["payload"]).get("kind") not in ("proposal","defect_proposal")):
                raise ValueError("Proposal is not withdrawable")
            reviews=self.db.execute("""SELECT id,status FROM tasks WHERE project=? AND role='reviewer'
                AND json_extract(payload,'$.kind')='proposal_review' AND json_extract(payload,'$.author_task')=?""",
                (row["project"],task_id)).fetchall()
            if any(r["status"]=="running" for r in reviews):
                raise ValueError("Cannot withdraw while reviewer is running")
            now=time.time()
            self.db.execute("UPDATE tasks SET status='superseded',updated=? WHERE id=?",(now,task_id))
            self.event("superseded",f"{by} withdrew local proposal; patch and review history retained, no remote mutation",task_id)
            for r in reviews:
                if r["status"] in ("ready","waiting_ci","waiting_owner","failed","interrupted"):
                    self.db.execute("UPDATE tasks SET status='superseded',updated=? WHERE id=?",(now,r["id"]))
                    self.event("superseded",f"Linked proposal withdrawn by {by.lower()}",r["id"])

    def retry(self, task_id):
        with self.transaction():
            row=self.db.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
            if row:
                payload=json.loads(row["payload"])
                if payload.get("kind") in ("proposal","defect_proposal"):
                    if row["status"]=="waiting_owner":
                        raise ValueError("Proposal awaits owner disposition; withdraw rather than replay")
                    self._check_proposal_overlap(row["project"],payload,exclude=task_id)
            cur = self.db.execute("""UPDATE tasks SET status='ready',result=NULL,updated=?,
                                  payload=CASE WHEN json_extract(payload,'$.kind')='local_validation'
                                  THEN json_set(payload,'$.retry_failed',json('true')) ELSE payload END
                                  WHERE id=? AND status IN ('failed','interrupted','waiting_owner','waiting_ci')""",
                                  (time.time(),task_id))
            if cur.rowcount != 1:
                raise ValueError("Task is not retryable")
            self.event("requeued","Explicit operator request",task_id)

    def recheck_locked(self, ids):
        """Run finished offline checks again from the start. The caller holds the transaction."""
        for task_id in ids:
            if self.db.execute("""UPDATE tasks SET status='ready',result=NULL,updated=?,
                    payload=json_set(payload,'$.retry_failed',json('true'),'$.fresh',json('true'))
                    WHERE id=? AND json_extract(payload,'$.kind')='local_validation'
                    AND status IN ('complete','waiting_owner','failed','interrupted','superseded')""",(time.time(),task_id)).rowcount!=1:
                raise ValueError("Finished local validation required")
            self.event("rechecked","Offline checks run again from the start",task_id)

    def supersede_issue(self, project, number, keep_keys=()):
        prefix=f"issue:{number}:"
        with self.transaction():
            rows=self.db.execute("SELECT id,dedupe FROM tasks WHERE project=? AND status IN ('ready','waiting_ci','waiting_owner')",(project,)).fetchall()
            for row in rows:
                if row["dedupe"].startswith(prefix) and row["dedupe"] not in keep_keys:
                    self.db.execute("UPDATE tasks SET status='superseded',updated=? WHERE id=?",(time.time(),row["id"]))
                    self.event("superseded","Issue changed, closed, or no longer opted in",row["id"])

    def heartbeat(self,state,stop_reason=None):
        with self.transaction():
            self.control("controller_state",state)
            self.control("controller_observed_at",str(time.time()))
            self.control("controller_stop_reason",stop_reason or "")

    def snapshot_marker(self):
        return {"controller_state":self.control("controller_state") or "unknown",
                "controller_observed_at":self.control("controller_observed_at"),
                "controller_stop_reason":self.control("controller_stop_reason") or None,
                "recovery_pending":self.control("recovery_pending")=="1"}

    def supersede(self, project, number, keep_key):
        # Only non-running PR review tasks belonging to the same exact PR.
        prefix = f"pr:{number}:"
        with self.transaction():
            rows = self.db.execute("SELECT id,dedupe FROM tasks WHERE project=? AND role='reviewer' AND status IN ('ready','waiting_ci','waiting_owner')",
                                   (project,)).fetchall()
            for row in rows:
                if row["dedupe"].startswith(prefix) and row["dedupe"] != keep_key:
                    self.db.execute("UPDATE tasks SET status='superseded',updated=? WHERE id=?", (time.time(),row["id"]))
                    self.event("superseded","Newer PR evidence available",row["id"])

    def snapshot(self):
        counts = {row["status"]:row["n"] for row in self.db.execute("SELECT status,count(*) n FROM tasks GROUP BY status")}
        return {**self.snapshot_marker(),"counts":counts,"paused":self.control("paused")=="1","pause_reason":self.control("pause_reason"),"dispatches_last_24h":self.usage_count(),"local_dispatches_last_24h":self.local_usage_count(),
                "tasks":[dict(r) for r in self.db.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 200")],
                "events":[dict(r) for r in self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100")]}

def private_state(state: Path):
    resolved=state.expanduser().resolve()
    source=Path(__file__).resolve().parent.parent
    if resolved==source or source in resolved.parents or any((p/".git").exists() or (p/".git").is_symlink() for p in (resolved,*resolved.parents)):
        raise ValueError("Controller state must be outside source and all Git checkouts")
    state.mkdir(parents=True,exist_ok=True,mode=0o700)
    if state.is_symlink() or not state.is_dir() or state.stat().st_uid!=os.getuid() or state.stat().st_mode&0o077:
        raise ValueError("Controller state directory must be private (0700)")
    return state

@contextmanager
def controller_lock(state: Path, wait=0):
    private_state(state)
    fd = os.open(state / "controller.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise ValueError("Controller lock must be private and regular")
        deadline=time.monotonic()+wait
        while True:
            try:
                fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic()>=deadline:raise RuntimeError("Another KikiOps controller is already running") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)
