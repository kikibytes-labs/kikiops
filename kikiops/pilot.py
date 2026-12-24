"""Disposable engineering integration pilot; never starts a real agent."""
from __future__ import annotations
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from .config import Config, Project, ProviderPolicy, load
from .controller import drain
from .defects import approval
from .dependencies import review_plan, enqueue_review
from .proposal import digest, load_verified
from .revisions import local_git_env
from .runner import run_analysis, snapshot
from .store import Queue
from . import merge_train

ROLES=("correctness","maintenance","reviewer")
MAPPING={"correctness":"claude","maintenance":"codex","reviewer":"codex"}
FIXTURES={"calc.py":"def value():\n    return 1\n",
          "other.py":"# Old comment\nVALUE = 4\n",
          "package.json":'{"private":true,"devDependencies":{"fixture-only":"1.0.0"}}\n',
          "package-lock.json":'{"lockfileVersion":3,"packages":{"":{"devDependencies":{"fixture-only":"1.0.0"}}}}\n'}

def _require(condition, message):
    if not condition:raise RuntimeError("Pilot failed: "+message)

def _new_root(destination):
    path=Path(destination).expanduser().absolute()
    resolved=path.resolve()
    source=Path(__file__).resolve().parent.parent
    if (resolved==source or source in resolved.parents or
        any((p/".git").exists() or (p/".git").is_symlink() for p in (resolved,*resolved.parents))):
        raise ValueError("Pilot directory must be outside source and Git checkouts")
    if path != resolved or path.exists() or path.is_symlink():
        raise ValueError("Choose a new, non-symlink pilot directory")
    path.mkdir(mode=0o700)
    return path

def _git(repo,*args,input=None):
    env=local_git_env()
    env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull)
    result=subprocess.run(["git","-C",str(repo),"-c","core.hooksPath="+os.devnull,
        "-c","commit.gpgsign=false",*args],input=input,capture_output=True,env=env,timeout=30)
    _require(result.returncode==0,"fixture Git command failed")
    return result.stdout.decode().strip()

def _fixture(root):
    repo=root/"fixture-repo";repo.mkdir(mode=0o700)
    _git(repo,"init","-b","main","--template=")
    _git(repo,"config","user.name","Synthetic Fixture")
    _git(repo,"config","user.email","fixture@example.invalid")
    _git(repo,"config","core.hooksPath",os.devnull)
    _git(repo,"config","commit.gpgsign","false")
    for path,content in FIXTURES.items():(repo/path).write_text(content)
    _git(repo,"add","--",".");_git(repo,"commit","-m","Synthetic fixture")
    base=_git(repo,"rev-parse","HEAD")
    _git(repo,"switch","-c","fixture-dependency")
    for path in ("package.json","package-lock.json"):
        (repo/path).write_text(FIXTURES[path].replace("1.0.0","1.0.1"))
    _git(repo,"add","--","package.json","package-lock.json")
    _git(repo,"commit","-m","Synthetic dependency candidate")
    candidate=_git(repo,"rev-parse","HEAD")
    _git(repo,"switch","main")
    return repo,base,candidate

def _regression(path,expected):
    env={k:v for k,v in local_git_env().items() if k in ("PATH","LANG","LC_ALL","TMPDIR")}
    result=subprocess.run([sys.executable,"-I","-B","-c",
        "import runpy,sys; print(runpy.run_path(sys.argv[1])['value']());",
        str(path)],env=env,capture_output=True,text=True,timeout=10)
    _require(result.returncode==0 and result.stdout.strip()==str(expected),"fixture result mismatch")
    return expected==2

def _simulate(root):
    repo,base,candidate=_fixture(root)
    project=Project("pilot",repo,None,"main",ROLES,role_providers=MAPPING,
                    defect_policy="evidence_backed_proposals")
    cfg=Config(root/"state",{"pilot":project},10,30,5,True,daily_max_jobs=10,
               live_proposals=True,providers={name:ProviderPolicy(True,True,True) for name in ("codex","claude")})
    q=Queue(cfg.state)
    try:
        manual={"kind":"manual","head":base}
        blocked,_=q.enqueue("pilot","reviewer","wait","P0","Fixture awaited check",manual)
        _require(q.enqueue("pilot","reviewer","wait","P0","Fixture awaited check",manual)==(blocked,False),"deduplication")
        context={"evidence_type":"reproduced","expected":"value returns 2","observed":"value returns 1",
                 "contract_basis":"Synthetic pilot specification","reproduction":"Call fixture value",
                 "regression_validation":"Require value to return 2"}
        defect,_=q.enqueue("pilot","correctness","bug","P1","Fixture defect proposal",
            {"kind":"defect_proposal","head":base,"paths":["calc.py"],
             "defect":approval("pilot","correctness",base,["calc.py"],context)})
        maint,_=q.enqueue("pilot","maintenance","comment","P2","Fixture comment proposal",
            {"kind":"proposal","head":base,"paths":["other.py"]})
        plan,_=review_plan(project,candidate,base)
        dep,_=enqueue_review(q,project,candidate,base,plan["plan_sha256"])
        _require(enqueue_review(q,project,candidate,base,plan["plan_sha256"])==(dep,False),"dependency deduplication")
        def invoke(_cfg,_root,tree,schema,prompt):
            if "changes" in schema["properties"]:
                path="calc.py" if "Fixture defect proposal" in prompt else "other.py"
                original=(tree/path).read_text()
                replacement=original.replace("return 1","return 2") if path=="calc.py" else original.replace("Old comment","Fixture comment")
                return {"summary":"Synthetic proposal","evidence":[],"changes":[
                    {"path":path,"original_sha256":digest(original.encode()),"replacement":replacement}]}
            status="waiting_ci" if "Fixture awaited check" in prompt else (
                "waiting_owner" if "owner-authorized DEFECT PROPOSAL" in prompt else "complete")
            return {"summary":"Synthetic review; no independent reviewer identity","risk":"UNKNOWN",
                    "status":status,"findings":[],"evidence":[],"next_step":"Fixture only"}
        processed,reason=drain(q,cfg,lambda task:run_analysis(task,cfg,invoke=invoke),live=True)
        view=q.snapshot();tasks={t["id"]:t for t in view["tasks"]}
        _require(processed==6 and reason=="queue exhausted" and view["counts"]==
                 {"waiting_ci":1,"waiting_owner":3,"complete":2},"queue lifecycle")
        _require(tasks[blocked]["status"]=="waiting_ci" and tasks[dep]["status"]=="complete","independent tasks continued")
        selected={e["message"] for e in view["events"] if e["kind"]=="provider_selected"}
        _require(selected=={"codex","claude"},"provider routing")
        for author in (defect,maint):
            manifest=json.loads(tasks[author]["result"])["proposal"]
            patch=load_verified(cfg.state,manifest,"pilot")
            reviews=[t for t in tasks.values() if t["role"]=="reviewer" and json.loads(t["payload"]).get("author_task")==author]
            _require(len(reviews)==1 and json.loads(reviews[0]["payload"])["proposal"]==manifest,"exact review handoff")
            with snapshot(project,base) as (_,tree):
                if author==defect:
                    _require(not _regression(tree/"calc.py",1),"baseline defect not reproduced")
                _git(tree,"apply","-",input=patch)
                if author==defect:_require(_regression(tree/"calc.py",2),"patched regression not resolved")
                else:
                    _require((tree/"other.py").read_text()=="# Fixture comment\nVALUE = 4\n","maintenance fixture changed unexpectedly")
        _require(_git(repo,"rev-parse","HEAD")==base and not _git(repo,"status","--porcelain") and not _git(repo,"remote"),"fixture source mutated")
        # Exercise the integration protocol without GitHub access. Coordinates
        # reference the real disposable Git commits; remote state is synthetic.
        lane=Project("pilot",repo,"example/example","main",ROLES)
        q.db.executescript(merge_train.SCHEMA)
        current_base=base
        def observe(_project,number):
            return {"state":"OPEN","head":candidate if number==1 else base,
                    "base":current_base,"reported_pr_base":current_base}
        merge_train.enqueue(q,lane,2,base,"P2",preflight_acknowledged=True,observer=observe)
        merge_train.enqueue(q,lane,1,candidate,"P1",preflight_acknowledged=True,observer=observe)
        reserved=merge_train.reserve(q,lane,observer=observe)["ticket"]
        _require(reserved["pr"]==1,"integration priority")
        reopened=Queue(cfg.state)
        try:
            _require(merge_train.list_train(reopened,lane)["entries"][0]==reserved,"integration reservation persisted")
            current_base=candidate
            _require(merge_train.inspect_slot(reopened,lane,observer=observe)["status"]=="changed_requires_review","integration drift gate")
            _require(merge_train.reserve(reopened,lane,observer=observe)["ticket"]==reserved,"integration slot silently replaced")
            merge_train.release(reopened,lane,reserved["id"],reserved["revision"],"deferred")
            _require(merge_train.reserve(reopened,lane,observer=observe)["ticket"]["pr"]==2,"integration continuation")
        finally:reopened.close()
        return {"simulation":True,"processed_tasks":processed,"counts":view["counts"],"stop_reason":reason,
                "checks":["waiting task did not block independent work","exact proposal and review handoffs",
                          "exact dependency candidate and deduplication","synthetic defect reproduced then resolved in snapshot",
                          "source unchanged and no remote","both provider routes exercised without adapters",
                          "integration priority, durable slot, detected drift and explicit continuation"],
                "integration_lane_simulated":True,
                "live_model_calls":0,"github_writes":0,"hosted_ci_runs":0,"real_provider_validation":False}
    finally:q.close()

def run(destination=None):
    if destination is None:
        with tempfile.TemporaryDirectory(prefix="kikiops-pilot-") as tmp:
            return _simulate(Path(tmp))
    root=_new_root(destination)
    repo,base,_=_fixture(root)
    config=root/"pilot-config.json"
    raw={"state":str(root/"state"),"projects":[{"name":"pilot","path":str(repo),
        "roles":["correctness","reviewer"],"role_providers":{"correctness":"claude","reviewer":"codex"}}],
        "max_jobs":2,"daily_max_jobs":2,"timeout_seconds":120,"live_analysis":False,
        "live_proposals":False,"background_enabled":False,
        "providers":{name:{"allow_existing_subscription":False,"paid_overage_disabled":False,
            "isolated_host_acknowledged":False} for name in ("codex","claude")}}
    with os.fdopen(os.open(config,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w") as f:json.dump(raw,f,indent=2)
    cfg=load(config)
    q=Queue(cfg.state)
    try:
        for role in ("correctness","reviewer"):
            q.enqueue("pilot",role,"pilot-"+role,"P2","Read-only synthetic fixture analysis",{"kind":"manual","head":base})
    finally:q.close()
    return {"prepared":True,"config":str(config),"state":str(cfg.state),"head":base,
            "ready_tasks":2,"live_enabled":False,"live_model_calls":0,"github_writes":0,"hosted_ci_runs":0,
            "next_step":"Verify existing subscription allowance, disabled paid overage and isolated host before explicit live opt-in."}
