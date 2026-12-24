"""Disposable integration simulation and explicit one-shot synthetic host pilot."""
from __future__ import annotations
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from .config import Config, Project, ProviderPolicy, load, read_private, provider_for
from .controller import drain
from .defects import approval
from .dependencies import review_plan, enqueue_review
from .proposal import digest, load_verified
from .revisions import local_git_env
from .runner import run_analysis, snapshot
from .store import Queue
from .providers import resolve_adapter
from . import merge_train

ROLES=("correctness","maintenance","reviewer")
MAPPING={"correctness":"claude","maintenance":"codex","reviewer":"codex"}
FIXTURES={"calc.py":"def value():\n    return 1\n",
          "other.py":"# Old comment\nVALUE = 4\n",
          "package.json":'{"private":true,"devDependencies":{"fixture-only":"1.0.0"}}\n',
          "package-lock.json":'{"lockfileVersion":3,"packages":{"":{"devDependencies":{"fixture-only":"1.0.0"}}}}\n'}
HOST_ROLES=("correctness","reviewer")
HOST_CHOICES=("mixed","codex","claude")
HOST_TITLE="Read-only synthetic fixture analysis"

def _host_config(root,provider):
    if provider not in HOST_CHOICES:raise ValueError("Choose mixed, codex or claude")
    mapping={role:MAPPING[role] if provider=="mixed" else provider for role in HOST_ROLES}
    return {"state":str(root/"state"),"projects":[{"name":"pilot","path":str(root/"fixture-repo"),
        "roles":list(HOST_ROLES),"role_providers":mapping}],
        "max_jobs":2,"daily_max_jobs":2,"timeout_seconds":120,"live_analysis":False,
        "live_proposals":False,"background_enabled":False,
        "providers":{name:{"allow_existing_subscription":False,"paid_overage_disabled":False,
            "isolated_host_acknowledged":False} for name in sorted(set(mapping.values()))}}

def _private_directory(path):
    try:info=path.lstat()
    except OSError:raise ValueError("Prepared private pilot directory unavailable") from None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077
            or path.resolve()!=path):
        raise ValueError("Pilot directory must be owner-only and non-symlink")

def _fixture_head(repo):
    head=_git(repo,"rev-parse","refs/heads/main^{commit}")
    if _git(repo,"rev-parse","HEAD")!=head or _git(repo,"remote"):
        raise ValueError("Prepared pilot must remain at its local synthetic base with no remote")
    expected=[]
    for path,content in sorted(FIXTURES.items()):
        b=content.encode();sha=hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
        expected.append(f"100644 blob {sha}\t{path}")
    if _git(repo,"ls-tree","-r","--full-tree",head).splitlines()!=expected:
        raise ValueError("Prepared pilot committed content differs from the synthetic fixture")
    return head

def _matches_task(task,head):
    role=task["role"]
    return (role in HOST_ROLES and task["project"]=="pilot" and task["dedupe"]=="pilot-"+role
            and task["severity"]=="P2" and task["title"]==HOST_TITLE
            and json.loads(task["payload"])=={"kind":"manual","head":head})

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

def run(destination=None,*,provider="mixed"):
    if destination is None:
        if provider!="mixed":raise ValueError("Provider selection applies only to a prepared host pilot")
        with tempfile.TemporaryDirectory(prefix="kikiops-pilot-") as tmp:
            return _simulate(Path(tmp))
    if provider not in HOST_CHOICES:raise ValueError("Unknown pilot provider")
    root=_new_root(destination)
    repo,base,_=_fixture(root)
    config=root/"pilot-config.json"
    raw=_host_config(root,provider)
    with os.fdopen(os.open(config,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w") as f:json.dump(raw,f,indent=2)
    cfg=load(config)
    q=Queue(cfg.state)
    try:
        for role in HOST_ROLES:
            q.enqueue("pilot",role,"pilot-"+role,"P2",HOST_TITLE,{"kind":"manual","head":base})
        # Write the binding last: incomplete preparations cannot be executed.
        with q.transaction():
            q.control("host_pilot_binding",json.dumps({"provider":provider,"head":base},sort_keys=True))
    finally:q.close()
    return {"prepared":True,"config":str(config),"state":str(cfg.state),"head":base,"provider":provider,
            "ready_tasks":2,"live_enabled":False,"live_model_calls":0,"github_writes":0,"hosted_ci_runs":0,
            "next_step":"Verify existing subscription allowance, disabled paid overage and isolated host before explicit live opt-in."}


def run_prepared(destination,*,provider=None,existing_subscription=False,no_paid_overage=False,isolated_host=False,
                 adapter_resolver=None):
    """One bounded, explicit CLI pilot against only built-in synthetic source.

    The disabled on-disk config is never activated. An attempt reserves the
    one-shot marker before dispatch; uncertain or failed results never replay.
    """
    if not all(v is True for v in (existing_subscription,no_paid_overage,isolated_host)):
        raise ValueError("Explicit subscription, disabled paid overage and isolated host acknowledgments required")
    if provider not in HOST_CHOICES:
        raise ValueError("Explicit prepared pilot provider required (mixed, codex or claude)")
    if os.getuid()==0 or os.getgid()==0:
        raise ValueError("Pilot requires an unprivileged dedicated account")
    root=Path(destination).expanduser().absolute()
    source=Path(__file__).resolve().parent.parent
    if root==source or source in root.parents or any((p/".git").exists() or (p/".git").is_symlink() for p in (root,*root.parents)):
        raise ValueError("Pilot directory must be outside source and Git checkouts")
    for path in (root,root/"fixture-repo",root/"state"):_private_directory(path)
    repo=root/"fixture-repo"
    if not (repo/".git").is_dir() or (repo/".git").is_symlink():
        raise ValueError("Prepared synthetic Git repository required")
    path=root/"pilot-config.json"
    raw=json.loads(read_private(path,128_000))
    expected=_host_config(root,provider)
    if json.dumps(raw,sort_keys=True)!=json.dumps(expected,sort_keys=True):
        raise ValueError("Prepared pilot config differs from the disabled generated fixture for the selected provider")
    # Use only the independently constructed fixture binding. Do not re-read
    # the config after comparison and allow a changed file to redirect state.
    mapping=expected["projects"][0]["role_providers"]
    cfg=Config(root/"state",{"pilot":Project("pilot",repo,None,"main",HOST_ROLES,role_providers=mapping)},
               2,120,60,False,daily_max_jobs=2,providers={name:ProviderPolicy() for name in set(mapping.values())})
    head=_fixture_head(repo)
    # Refuse a lost or substituted DB rather than creating new fixture tasks.
    if not (cfg.state/"queue.sqlite").is_file():raise ValueError("Prepared pilot queue unavailable")
    authorized=replace(cfg,live_analysis=True,providers={name:ProviderPolicy(True,True,True) for name in cfg.providers})
    resolver=adapter_resolver or resolve_adapter
    q=Queue(cfg.state)
    try:
        with q.transaction():
            if q.control("host_pilot_attempted") is not None:
                raise ValueError("Prepared pilot already attempted; inspect reports, do not retry it")
            if q.control("host_pilot_binding")!=json.dumps({"provider":provider,"head":head},sort_keys=True):
                raise ValueError("Prepared pilot provider or fixture binding differs; prepare a new fixture")
            rows=q.db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            if (len(rows)!=2 or {r["role"] for r in rows}!=set(HOST_ROLES)
                    or any(r["status"]!="ready" or r["result"] is not None or not _matches_task(r,head) for r in rows)
                    or q.db.execute("SELECT 1 FROM usage LIMIT 1").fetchone()
                    or q.db.execute("SELECT 1 FROM local_usage LIMIT 1").fetchone()
                    or q.control("paused")=="1" or q.control("recovery_pending")=="1"
                    or q.control("controller_state") is not None
                    or q.db.execute("SELECT 1 FROM sqlite_master WHERE name='merge_train'").fetchone()):
                raise ValueError("Pilot queue differs from two untouched synthetic ready tasks")
            ids={r["id"]:r["role"] for r in rows}
            q.control("host_pilot_attempted","1")
            q.event("host_pilot_attempted","One-shot synthetic host pilot authorized; no replay")
        attempted=set()
        def guarded(task):
            # Even a concurrent local enqueue cannot invoke a model for a task
            # beyond the exact two initially inspected; no arbitrary project.
            if ids.get(task["id"])!=task["role"] or task["id"] in attempted or not _matches_task(task,head):
                raise ValueError("Non-fixture task refused by pilot")
            attempted.add(task["id"])
            adapter=resolver(provider_for(authorized.projects["pilot"],task["role"]))
            def checked(config,outer,tree,schema,prompt):
                found={p.relative_to(tree).as_posix():p for p in tree.rglob("*") if p.is_file() or p.is_symlink()}
                if (set(found)!=set(FIXTURES) or any(p.is_symlink() or p.read_bytes()!=FIXTURES[name].encode()
                                                      for name,p in found.items())):
                    raise ValueError("Model snapshot differs from synthetic fixture; invocation refused")
                return adapter(config,outer,tree,schema,prompt)
            return run_analysis(task,authorized,invoke=checked)
        count,reason=drain(q,authorized,guarded,live=True)
        rows=q.db.execute("SELECT id,status,result FROM tasks ORDER BY id").fetchall()
        reports=sum(r["id"] in ids and r["status"] in ("complete","waiting_ci","waiting_owner") and r["result"] is not None for r in rows)
        return {"pilot_attempted":True,"provider":provider,"processed_tasks":count,"dispatch_reservations":q.usage_count(),
                "structured_reports":reports,"stop_reason":reason,"status":"reports_received" if reports==2 else "incomplete",
                "provider_mode":"configured_cli" if adapter_resolver is None else "injected_fixture",
                "disk_config_live_enabled":False,"github_writes":0,"hosted_ci_runs":0,
                "billing_entitlement_verified":False,"independent_review_verified":False,
                "next_step":"Inspect private reports; no automatic retry or production cutover."}
    finally:q.close()
