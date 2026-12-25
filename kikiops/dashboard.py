"""Local, authenticated, read-only and minimized dashboard."""
from pathlib import Path
from .store import Queue
from .dashboard_security import serve_dashboard


def dashboard_status(state):
    q=Queue(state)
    try:
        counts={row["status"]:row["n"] for row in q.db.execute("SELECT status,count(*) n FROM tasks GROUP BY status")}
        # Keep dispatchable/running work visible even if old, without exposing reports,
        # raw provider metadata or the potentially private pause reason.
        roles=[dict(r) for r in q.db.execute("""SELECT role,
            sum(status='ready') AS ready,sum(status='running') AS running,
            sum(status IN ('waiting_ci','waiting_owner')) AS waiting
            FROM tasks WHERE status IN ('ready','running','waiting_ci','waiting_owner')
            GROUP BY role ORDER BY role""")]
        # The integration table is optional in existing/demonstration state.
        # Do not initialize it, fetch GitHub, or expose exact SHAs or history.
        train=[]
        if q.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_train'").fetchone():
            train=[dict(r) for r in q.db.execute("""SELECT id,repository,target,pr,severity,status,updated
                FROM merge_train WHERE status IN ('queued','reserved')
                ORDER BY CASE status WHEN 'reserved' THEN 0 ELSE 1 END,rank,id LIMIT 201""")]
        from .autonomy import summary
        log=summary(q,50)
        return {"needs_you":[{k:r[k] for k in ("id","project","title","note")} for r in log["needs_you"]],"changes":log["changes"],"roles":roles,**q.snapshot_marker(),"counts":counts,"paused":q.control("paused")=="1",
                "integration_train":{"entries":train[:200],"truncated":len(train)>200},
                "dispatches_last_24h":q.usage_count(),"local_dispatches_last_24h":q.local_usage_count(),
                "tasks":[dict(r) for r in q.db.execute(
                    "SELECT id,project,role,severity,title,status,result IS NOT NULL AS has_report FROM tasks ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'ready' THEN 1 ELSE 2 END,rank,id DESC LIMIT 200")],
                "events":[dict(r) for r in q.db.execute(
                    "SELECT id,task_id,kind,created FROM events ORDER BY id DESC LIMIT 100")]}
    finally:q.close()


def serve(state,port):
    page=(Path(__file__).parent/"dashboard.html").read_bytes()
    serve_dashboard(page,lambda:dashboard_status(state),port,"KikiOps Control Center")
