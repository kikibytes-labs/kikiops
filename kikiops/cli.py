from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from .config import Config, Project, ROLES, load
from .controller import drain
from .dashboard import serve
from .github import sync
from .runner import demo_runner, run_analysis, git
from .store import Queue, controller_lock

def parser():
    p=argparse.ArgumentParser(prog="kikiops")
    p.add_argument("--config",default="~/.config/kikiops/config.json")
    sub=p.add_subparsers(dest="command",required=True)
    d=sub.add_parser("demo",help="Exercise isolated simulated queue, no AI or GitHub calls")
    d.add_argument("--state",default="~/.local/state/kikiops-demo")
    d.add_argument("--serve",action="store_true")
    d.add_argument("--port",type=int,default=8787)
    a=sub.add_parser("add",help="Queue a read-only analysis of current committed HEAD")
    a.add_argument("project");a.add_argument("role",choices=ROLES);a.add_argument("title")
    a.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2")
    sub.add_parser("sync",help="Ingest current GitHub PR evidence without mutations")
    run=sub.add_parser("run",help="Run queued live analysis only when explicitly enabled")
    run.add_argument("--live",action="store_true",required=True);run.add_argument("--watch",action="store_true")
    run.add_argument("--sync",action="store_true",help="Read GitHub periodically while running")
    sub.add_parser("status")
    sub.add_parser("pause")
    sub.add_parser("resume")
    r=sub.add_parser("retry");r.add_argument("task",type=int)
    s=sub.add_parser("dashboard");s.add_argument("--port",type=int,default=8787)
    return p

def demo(args):
    state=Path(args.state).expanduser().resolve()
    if state.name!="kikiops-demo":
        raise ValueError("Demo state directory must be named kikiops-demo")
    cfg=Config(state,{"sample":Project("sample",Path("/nonexistent"),None,"main",ROLES)},8,60,10,False)
    q=Queue(state)
    try:
        if q.db.execute("SELECT count(*) FROM tasks WHERE project!='sample' OR json_extract(payload,'$.kind')!='demo'").fetchone()[0]:
            raise ValueError("Demo requires dedicated fixture-only state")
        for role,key,priority,title,status in [
            ("reviewer","one","P0","Review critical regression evidence","waiting_ci"),
            ("correctness","two","P1","Inspect failing lifecycle invariant","complete"),
            ("maintenance","three","P2","Review scoped maintenance suggestion","waiting_owner"),
            ("performance","four","P2","Assess measured hotspot","complete"),
            ("reviewer","five","P2","Review independent change","complete")]:
            q.enqueue("sample",role,key,priority,title,{"kind":"demo","demo_status":status})
        n,why=drain(q,cfg,demo_runner)
        print(json.dumps({"simulated_jobs":n,"stop_reason":why,"counts":q.snapshot()["counts"]},indent=2))
    finally:q.close()
    if args.serve:serve(state,args.port)
    return 0

def main(argv=None):
    os.umask(0o077)
    a=parser().parse_args(argv)
    try:
        if a.command=="demo":return demo(a)
        cfg=load(Path(a.config).expanduser())
        q=Queue(cfg.state)
        try:
            if a.command=="status":
                s=q.snapshot()
                print(json.dumps({"paused":s["paused"],"pause_reason":s["pause_reason"],"counts":s["counts"],
                                  "tasks":[{k:t[k] for k in ("id","project","role","title","severity","status")} for t in s["tasks"]]},indent=2))
            elif a.command=="add":
                project=cfg.projects.get(a.project)
                if not project or a.role not in project.roles:
                    raise ValueError("Project/role not allowlisted")
                head=git(project.path,"rev-parse","HEAD").decode().strip()
                key="manual:"+hashlib.sha256(json.dumps([a.role,head,a.title]).encode()).hexdigest()
                i,new=q.enqueue(a.project,a.role,key,a.priority,a.title,{"kind":"manual","head":head})
                print(f"Task {i}: {'queued' if new else 'already recorded'}")
            elif a.command=="sync":
                with controller_lock(cfg.state):
                    print(f"New review tasks: {sum(sync(q,p) for p in cfg.projects.values())}")
            elif a.command=="run":
                if not cfg.live_analysis:
                    raise ValueError("Set live_analysis=true only after reviewing security and allowance requirements")
                n,why=drain(q,cfg,lambda t:run_analysis(t,cfg),watch=a.watch,intake=a.sync)
                print(f"Dispatched {n} task(s); {why}")
            elif a.command=="pause":
                q.control("pause_reason","Operator requested pause after active task");q.control("paused","1")
                print("Paused new dispatch; active analysis is not cancelled")
            elif a.command=="resume":
                with controller_lock(cfg.state):
                    q.control("pause_reason","");q.control("paused","0")
                print("Dispatch enabled; run controller explicitly")
            elif a.command=="retry":
                with controller_lock(cfg.state):q.retry(a.task)
                print("Task requeued")
            elif a.command=="dashboard":serve(cfg.state,a.port)
        finally:q.close()
        return 0
    except KeyboardInterrupt:return 130
    except (ValueError,OSError,RuntimeError,KeyError) as e:
        print(f"KikiOps: {e}",file=sys.stderr);return 1
