"""Owner-defined local validation planning, exact-evidence reuse and execution."""
from __future__ import annotations
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import fcntl
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import threading
import time
import uuid
from . import __version__

from .config import NAME, integer
from .host_security import boot_id, private_metadata
from .local_executor import LocalDocker
from .store import private_state
from .privacy import findings
from .validation_snapshot import (candidate_paths, materialize, index_evidence, history_evidence,
                                  validate_history_limits, HISTORY_SUMMARY, safe_path)

SCHEMA=1
IMAGE=re.compile(r"^sha256:[0-9a-f]{64}$")
WORKSPACE_CLAIM="workspace.json"
CHANGED_PATHS="{changed_paths}"
BAD_STATUSES={"failed","blocked","timeout","interrupted","running"}


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def private_plan_file(path, project, state):
    path=Path(path).expanduser().absolute()
    if path.is_symlink() or not path.is_file() or path.stat().st_mode&0o077:
        raise ValueError("Local validation plan must be a private regular file (0600)")
    resolved=path.resolve()
    roots=(Path(__file__).resolve().parent.parent,project.path.resolve(),state.resolve())
    if any(root==resolved or root in resolved.parents for root in roots):
        raise ValueError("Local validation plan must be outside source, state and managed project")
    if path.stat().st_size>64_000:
        raise ValueError("Local validation plan exceeds size limit")
    contents=path.read_bytes()
    if findings(contents):
        raise ValueError("Potential credential pattern in validation plan; remove it privately")
    return json.loads(contents)


def paths(value):
    if not isinstance(value,list) or len(value)>100:
        raise ValueError("Paths must be bounded arrays")
    for item in value:
        if not isinstance(item,str) or not item or len(item)>300:
            raise ValueError("Invalid change selector")
        core=item.removesuffix("/")
        p=PurePosixPath(core)
        if p.is_absolute() or str(p)!=core or any(x in (".","..") for x in p.parts) or re.search(r"[*?\[\]\\\x00-\x1f]",item):
            raise ValueError("Selectors must be exact paths or directory prefixes ending in /")
    return list(dict.fromkeys(value))


def known_gaps(value):
    """Checks the operator knows this plan does not run. They inform reviewers and never count as evidence."""
    if (not isinstance(value,list) or len(value)>10 or any(not isinstance(gap,dict) or set(gap)!={"name","reason","covered_by"}
            or any(not isinstance(text,str) or not text.strip() or len(text)>300 or not text.isprintable() for text in gap.values()) for gap in value)
            or len({gap["name"] for gap in value})!=len(value)):
        raise ValueError("Known gaps must be up to ten distinct entries with a short name, reason and covered_by")
    return value


def resource_limits(limits, max_snapshot_mb):
    if not isinstance(limits,dict) or set(limits)!={"cpus","memory_mb","pids","workspace_mb"}:
        raise ValueError("Explicit local resource limits required")
    integer(limits["cpus"],1,8,"cpus")
    integer(limits["memory_mb"],256,16384,"memory_mb")
    integer(limits["pids"],16,512,"pids")
    integer(limits["workspace_mb"],64,8192,"workspace_mb")
    if max_snapshot_mb>=limits["workspace_mb"] or limits["workspace_mb"]>=limits["memory_mb"]:
        raise ValueError("Snapshot limit must be below workspace limit, which must be below memory limit")
    return limits


def command_line(argv):
    if (not isinstance(argv,list) or not 1<=len(argv)<=60 or
            any(not isinstance(arg,str) or len(arg)>4096 or "\0" in arg for arg in argv) or
            not argv[0].startswith("/") or argv[0].startswith("//")):
        raise ValueError("Owner-defined argv with an absolute in-container executable required")
    if any(CHANGED_PATHS in arg and arg!=CHANGED_PATHS for arg in argv):
        raise ValueError("The changed paths must be an argument of their own")
    return argv


def with_changed(step, changed):
    """The step with the files the candidate changed, as one JSON argument taken only from KikiOps' own Git diff."""
    if CHANGED_PATHS not in step["argv"]:return step
    names=sorted(str(safe_path(name.encode())) for name in changed);text=json.dumps(names)
    if len(names)>100 or len(text)>16_000:raise ValueError("Too many changed files for a check of changed files")
    return {**step,"argv":[text if arg==CHANGED_PATHS else arg for arg in step["argv"]],"changed_paths":names}


def validate_plan(raw, project):
    required={"schema","enabled","isolated_host_acknowledged","project","docker_socket","image_id",
              "environment_epoch","cache_hours","max_snapshot_mb","resources","full_paths","checks"}
    optional={"workspace_exec","git_index","git_commit","git_history","known_gaps","quick_checks","parallel","nightly_checks","format"}
    if (not isinstance(raw,dict) or not required<=set(raw) or set(raw)-required-optional
            or type(raw["schema"]) is not int or raw["schema"]!=SCHEMA):
        raise ValueError("Invalid local validation plan schema")
    if raw["project"]!=project.name:
        raise ValueError("Validation plan project mismatch")
    if any(type(raw[key]) is not bool for key in ("enabled","isolated_host_acknowledged")):
        raise ValueError("Validation flags must be booleans")
    if type(raw.get("workspace_exec",False)) is not bool:
        raise ValueError("Workspace execution requires an explicit boolean policy")
    if type(raw.get("git_index",False)) is not bool:
        raise ValueError("Git index evidence requires an explicit boolean policy")
    commit=raw.get("git_commit",False)
    if type(commit) is not bool or (commit and raw.get("git_index") is not True):
        raise ValueError("Commit evidence requires explicit git_index and git_commit policies")
    # Preserve existing plan/cache identities when this capability is unused.
    gaps=known_gaps(raw.get("known_gaps",[]))
    raw={k:v for k,v in raw.items() if k not in ("git_commit","known_gaps")}
    if gaps:raw["known_gaps"]=gaps
    raw={**raw,"workspace_exec":raw.get("workspace_exec",False),"git_index":raw.get("git_index",False)}
    if commit:raw["git_commit"]=True
    if "git_history" in raw:
        if not commit:raise ValueError("Complete history requires explicit git_index and git_commit policies")
        raw["git_history"]=validate_history_limits(raw["git_history"])
    socket=raw["docker_socket"]
    if not isinstance(socket,str) or not Path(socket).expanduser().is_absolute() or "://" in socket:
        raise ValueError("Only an explicitly configured local Unix socket is supported")
    if not isinstance(raw["image_id"],str) or not IMAGE.fullmatch(raw["image_id"]):
        raise ValueError("Immutable locally present image ID required, never a mutable tag")
    if not isinstance(raw["environment_epoch"],str) or not NAME.fullmatch(raw["environment_epoch"]):
        raise ValueError("Explicit environment version required")
    integer(raw["cache_hours"],1,168,"cache_hours")
    integer(raw["max_snapshot_mb"],1,2048,"max_snapshot_mb")
    # A history pack travels with the snapshot into every workspace.
    transfer=raw["max_snapshot_mb"]+(raw["git_history"]["max_pack_mb"] if "git_history" in raw else 0)
    resource_limits(raw["resources"],transfer)
    raw={**raw,"full_paths":paths(raw["full_paths"])}
    checks=raw["checks"]
    if not isinstance(checks,list) or not 1<=len(checks)<=20:
        raise ValueError("Provide one to twenty owner-approved checks")
    seen=set();parsed=[]
    for check in checks:
        if not isinstance(check,dict) or set(check)-{"resources"}!={"name","argv","timeout_seconds","paths"}:
            raise ValueError("Invalid check definition")
        name=check["name"];argv=check["argv"]
        if not isinstance(name,str) or not NAME.fullmatch(name) or name in seen:
            raise ValueError("Invalid/duplicate check name")
        seen.add(name)
        command_line(argv)
        integer(check["timeout_seconds"],1,3600,"check timeout")
        if "resources" in check:resource_limits(check["resources"],transfer)
        parsed.append({**check,"paths":paths(check["paths"])})
    if "format" in raw:
        step=raw["format"]
        if not isinstance(step,dict) or set(step)!={"argv","timeout_seconds"} or CHANGED_PATHS not in command_line(step["argv"]):
            raise ValueError("The formatting step needs argv with the changed paths, and timeout_seconds")
        integer(step["timeout_seconds"],1,600,"format timeout")
    nightly=raw.get("nightly_checks",[])
    if (not isinstance(nightly,list) or any(not isinstance(name,str) for name in nightly) or len(set(nightly))!=len(nightly)
            or not set(nightly)<=seen or "nightly_checks" in raw and not nightly):
        raise ValueError("Nightly checks must be distinct names of checks in this plan")
    # Avoid accidentally approving a configuration that only runs on optional paths.
    if not any(not check["paths"] for check in parsed if check["name"] not in nightly):
        raise ValueError("At least one always-run core check is required")
    for group in ([c for c in parsed if c["name"] not in nightly],[c for c in parsed if c["name"] in nightly]):
        if sum(c["timeout_seconds"] for c in group)>7200:
            raise ValueError("Total suite timeout exceeds two-hour maximum")
    if "parallel" in raw:
        # The limits of all containers that run at once never add up to more than this.
        bound=raw["parallel"]
        if not isinstance(bound,dict) or set(bound)!={"checks","cpus","memory_mb"}:
            raise ValueError("Checks side by side need explicit checks, cpus and memory_mb bounds")
        integer(bound["checks"],1,8,"parallel checks")
        integer(bound["cpus"],1,64,"parallel cpus")
        integer(bound["memory_mb"],256,131072,"parallel memory_mb")
        if any(check.get("resources",raw["resources"])[key]>bound[key] for check in parsed for key in ("cpus","memory_mb")):
            raise ValueError("Every check must fit into the parallel bounds alone")
        if bound["checks"]==1:raw={k:v for k,v in raw.items() if k!="parallel"}
    if "quick_checks" in raw:
        # Only these run before a pull request. The exact merge candidate always gets every check.
        quick=raw["quick_checks"]
        if not isinstance(quick,list) or not quick or any(not isinstance(name,str) for name in quick) or len(set(quick))!=len(quick) or not set(quick)<=seen-set(nightly):
            raise ValueError("Quick checks must be distinct names of checks in this plan")
        raw={k:v for k,v in raw.items() if k!="quick_checks"}
        if len(quick)<len(parsed)-len(nightly):raw["quick_checks"]=[check["name"] for check in parsed if check["name"] in quick]
    return {**raw,"checks":parsed}


def required_checks(plan):
    """What a full run covers: every check except the nightly ones, which run on the base only."""
    return [check for check in plan["checks"] if check["name"] not in plan.get("nightly_checks",[])]


def matches(name, selector):
    return name.startswith(selector) if selector.endswith("/") else name==selector


def sensitive_path(name):
    leaf=PurePosixPath(name).name.lower()
    return (name.startswith((".github/",".gitlab/","ci/")) or leaf in {
        "makefile","dockerfile","package.json","package-lock.json","pyproject.toml","setup.py","setup.cfg",
        "requirements.txt","pubspec.yaml","pubspec.lock","pom.xml","build.gradle","build.gradle.kts",
        "settings.gradle","settings.gradle.kts","gradle.properties","cargo.toml","cargo.lock","go.mod","go.sum",
        "gemfile","gemfile.lock","composer.json","composer.lock","conftest.py","pytest.ini",
        "tox.ini","firebase.json","yarn.lock","pnpm-lock.yaml",".gitattributes",".gitmodules"}
        or leaf.endswith((".lock",".sh",".bash",".ps1",".gradle",".yml",".yaml",".toml")))


def select_checks(plan, changed, *, targeted, includes_base):
    required=required_checks(plan)
    if not targeted or not includes_base or not changed:
        return required,"full"
    selectors=[s for c in required for s in c["paths"]]
    for name in changed:
        if sensitive_path(name) or any(matches(name,s) for s in plan["full_paths"]) or not any(matches(name,s) for s in selectors):
            return required,"full"
    chosen=[c for c in required if not c["paths"] or any(matches(n,s) for n in changed for s in c["paths"])]
    return chosen,"full" if len(chosen)==len(required) else "targeted"


@contextmanager
def exclusive(state):
    folder=private_state(private_state(state)/"validation")
    path=folder/"validation.lock"
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_mode&0o077)):
        raise ValueError("Validation lock must be private and regular")
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError("A local validation session is already active") from None
        yield folder
    finally:os.close(fd)


def assert_no_active(folder):
    if next(folder.glob("active*.json"),None) is not None:
        raise ValueError("Previous local container cleanup is unconfirmed; inspect every private validation/active*.json before resuming")


def workspace_claim(name):
    return canonical({"schema":1,"kind":"history-validation-workspace","name":name})


def discard_stale_runs(folder, current):
    """Remove only history workspaces abandoned by a killed controller.

    Callers hold the exclusive validation lock and have confirmed no active run.
    A directory must carry the claim written at its creation, naming itself;
    its name alone proves nothing, so saved or renamed evidence is left alone.
    """
    try:
        for path in folder.iterdir():
            claim=path/WORKSPACE_CLAIM
            if (path.name==current.name or private_metadata(path,"directory")!="private"
                    or private_metadata(claim,"file")!="private"
                    or claim.stat().st_size>1000 or claim.read_bytes()!=workspace_claim(path.name)):continue
            # The claim goes last, so an interrupted removal can be resumed.
            for child in path.iterdir():
                if child.name==WORKSPACE_CLAIM:continue
                if child.is_dir() and not child.is_symlink():shutil.rmtree(child)
                else:child.unlink()
            claim.unlink();path.rmdir()
    except OSError:
        # Snapshot pathnames may contain a credential; never surface them.
        raise ValueError("Abandoned validation workspace could not be removed; inspect private state") from None


def sync_directory(folder):
    fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY)
    try:
        try:os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL,errno.ENOTSUP):raise
    finally:os.close(fd)


def mark_active(folder, key, name, slot=0):
    # Containers that run side by side each have their own marker.
    path=folder/(f"active-{slot}.json" if slot else "active.json")
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as f:
        f.write(canonical({"key":key,"container":name,"started_at":time.time(),"boot":boot_id()}))
        f.flush();os.fsync(f.fileno())
    sync_directory(folder)
    return path


def containers_left(plan):
    """Whether the engine still knows any validation container. Raises if it cannot answer."""
    with tempfile.TemporaryDirectory(prefix="engine-") as root:
        return bool(LocalDocker(plan,Path(root)).read(["ps","--all","--quiet","--filter","name=kikiops-validation-"]))


def markers_of_earlier_boot(state):
    """Every leftover marker, or None unless all of them are known to come from before this start of the machine."""
    now=boot_id();markers=sorted((Path(state)/"validation").glob("active*.json"))
    for path in markers:
        if private_metadata(path,"file")!="private" or path.stat().st_size>10_000:return None
        boot=json.loads(path.read_text()).get("boot")
        if not now or not boot or boot==now:return None
    return markers


def prepare_history(folder, key, project, candidate, destination, limits):
    from .correction import GitCleanupUnconfirmed
    # A killed controller or an unconfirmed Git process keeps this marker, so no
    # later run can start before the operator inspects it.
    active=mark_active(folder,key,"history-preparation")
    try:return history_evidence(project,candidate,destination,limits)
    except GitCleanupUnconfirmed:
        active=None
        raise
    finally:
        if active is not None:
            active.unlink();sync_directory(folder)


def read_receipt(folder, key):
    path=folder/(key+".json")
    if not path.exists() and not path.is_symlink():return None
    if path.is_symlink() or not path.is_file() or path.stat().st_mode&0o077 or path.stat().st_size>300_000:
        raise ValueError("Validation receipt is not a private regular bounded file")
    record=json.loads(path.read_text())
    if (not isinstance(record,dict) or record.get("key")!=key or record.get("status") not in BAD_STATUSES|{"passed"}
            or type(record.get("finished_at")) not in (float,int,type(None))):
        raise ValueError("Invalid validation receipt")
    return record


def save_receipt(folder,key,record):
    # Only the controller writes receipts; no state is mounted into the container.
    fd,tmp=tempfile.mkstemp(prefix=".receipt-",dir=folder)
    try:
        with os.fdopen(fd,"wb") as file:
            file.write(canonical(record));file.flush();os.fsync(file.fileno())
        os.replace(tmp,folder/(key+".json"))
        sync_directory(folder)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def plan_run(project, plan, candidate, base, targeted, checks=None):
    includes,changed=candidate_paths(project,candidate,base)
    selected,mode=select_checks(plan,changed,targeted=targeted,includes_base=includes)
    if checks is not None:
        selected=[c for c in plan["checks"] if isinstance(checks,list) and c["name"] in checks]
        if not selected or len(selected)!=len(checks):raise ValueError("Distinct approved check names required")
        mode="full" if all(c in selected for c in required_checks(plan)) else "targeted"
    return selected,changed,{"schema":SCHEMA,"project":project.name,"candidate":candidate,"base":base,
                     "includes_supplied_base":includes,"plan_digest":digest(plan),"mode":mode,
                     "changed_path_count":len(changed),"checks":[{"name":c["name"],"status":"planned"} for c in selected],
                     "status":"planned","merge_authorized":False,"github_checks_verified":False}


def receipt_identity(context, check):
    """What one receipt is about. The files a check was given are part of it."""
    return {**context,"check":check["name"],**({"changed_paths":check["changed_paths"]} if "changed_paths" in check else {})}


def formatted(project, state, plan, head, files, executor_factory=None):
    """These new file contents as the plan's own formatter leaves them, in the same offline container as a check.

    The command prints one JSON object of path to content as its last line. It can only answer for the given files.
    """
    simple={k:v for k,v in plan.items() if k not in ("git_commit","git_history")}|{"git_index":False}
    with exclusive(state) as folder, tempfile.TemporaryDirectory(prefix="validation-",dir=folder) as temp:
        assert_no_active(folder)
        root=Path(temp);source=root/"source";executor=(executor_factory or LocalDocker)(simple,root);executor.fingerprint()
        materialize(project,head,source,max_bytes=plan["max_snapshot_mb"]*1024*1024)
        for name,text in files.items():(source/safe_path(name.encode())).write_text(text)
        name="kikiops-validation-"+uuid.uuid4().hex;active=mark_active(folder,"format",name);gone=False
        try:
            result=executor.run(source,{"name":"format",**with_changed(plan["format"],files),"output_bytes":2_000_000},name=name)
            gone=result.get("cleanup_confirmed") is True
        except BaseException as error:
            gone=getattr(error,"cleanup_confirmed",None) is True
            raise
        finally:
            if gone:active.unlink();sync_directory(folder)
    if not gone or result.get("status")!="passed":raise ValueError("The formatting step did not finish")
    answer=json.loads((result.get("output_tail") or "").strip().split("\n")[-1])
    if not isinstance(answer,dict) or not set(answer)<=set(files) or any(not isinstance(text,str) for text in answer.values()):
        raise ValueError("The formatting step may only answer for the files it was given")
    return {**files,**answer}


def ends_run(record):
    """Whether no further check may start: the executor failed, or a container may still be there."""
    return record["status"]=="blocked" or record.get("cleanup_confirmed") is not True


def side_by_side(jobs, plan, run_one):
    """Run checks at once within the plan's bounds. Checks start in plan order.

    A timeout beside other checks may only show that the machine was busy, so that
    check runs once more alone, and only that answer counts.
    """
    bound=plan["parallel"];stop=threading.Event();records={};running={};again=[];ended=False
    limits=lambda job:job[0].get("resources",plan["resources"])
    def fits(job):
        used=[limits(other) for other,_ in running.values()]+[limits(job)]
        return len(used)<=bound["checks"] and all(sum(one[key] for one in used)<=bound[key] for key in ("cpus","memory_mb"))
    waiting=list(jobs)
    with ThreadPoolExecutor(bound["checks"]) as pool:
        try:
            shared=set()
            while running or waiting and not ended:
                while waiting and not ended and fits(waiting[0]):
                    job=waiting.pop(0);slot=min(set(range(bound["checks"]))-{used for _,used in running.values()})
                    running[pool.submit(run_one,*job,slot,stop,shared)]=(job,slot)
                    if len(running)>1:shared|={other[0]["name"] for other,_ in running.values()}
                for future in wait(running,return_when=FIRST_COMPLETED).done:
                    job,_=running.pop(future);record=records[job[0]["name"]]=future.result()
                    if ends_run(record):ended=True
                    elif record.get("look_again"):again.append(job)
            for job in [job for job in jobs if job in again]:
                # Without that second look the timeout says nothing about the check.
                record=records.pop(job[0]["name"]) if ended else pool.submit(run_one,*job,0,stop).result()
                if not ended:records[job[0]["name"]]=record;ended=ends_run(record)
        except BaseException:
            # Leaving the pool waits until every worker has stopped its own container.
            stop.set()
            raise
    return records


def run_local(project, state, plan, candidate, base=None, *, targeted=False, execute=False,
              retry_failed=False, fresh=False, evidence_only=False, checks=None, executor_factory=LocalDocker, now=time.time):
    plan=validate_plan(plan,project)
    selected,changed,report=plan_run(project,plan,candidate,base,targeted,checks)
    if execute and evidence_only:raise ValueError("Choose execution or evidence-only inspection")
    if (retry_failed or fresh) and not execute:raise ValueError("Retry requires explicit execution")
    if not execute and not evidence_only:return report
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Explicit local execution and isolated-host acknowledgment required")
    if not report["includes_supplied_base"] and any(CHANGED_PATHS in check["argv"] for check in selected):
        raise ValueError("A check of changed files needs a candidate on top of its base")
    selected=[with_changed(check,changed) for check in selected]
    with exclusive(state) as folder, tempfile.TemporaryDirectory(prefix="validation-",dir=folder) as temp:
        assert_no_active(folder)
        root=Path(temp)
        if execute and "git_history" in plan:
            fd=os.open(root/WORKSPACE_CLAIM,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,"wb") as claim:claim.write(workspace_claim(root.name))
            discard_stale_runs(folder,root)
        executor=executor_factory(plan,root)
        environment=executor.fingerprint()
        context={"schema":SCHEMA,"validator_version":__version__,"project":project.name,"repository":project.repository,
                 "checkout":str(project.path.resolve()),"candidate":candidate,"base":base,
                 "plan_digest":report["plan_digest"],"environment":environment}
        report["environment_digest"]=digest(environment)
        report["evidence_only"]=evidence_only
        known={};jobs=[];ended=False
        for check in selected:
            identity=receipt_identity(context,check);key=digest(identity)
            previous=read_receipt(folder,key)
            if previous and any(previous.get(k)!=v for k,v in identity.items()):
                raise ValueError("Validation receipt identity mismatch")
            when=now()
            if previous and not fresh and previous["status"]=="passed" and type(previous.get("exit_code")) is int and previous["exit_code"]==0 and previous.get("cleanup_confirmed") is True and previous["finished_at"] is not None and 0<=when-previous["finished_at"]<=plan["cache_hours"]*3600:
                known[check["name"]]={"name":check["name"],"status":"passed","cached":True,"receipt":key,"finished_at":previous["finished_at"]}
            elif evidence_only:
                known[check["name"]]={"name":check["name"],"status":"no_current_pass","cached":False}
            elif not ended and previous and previous["status"] in BAD_STATUSES and not (retry_failed or fresh):
                known[check["name"]]={"name":check["name"],"status":previous["status"],"cached":True,"receipt":key}
                # An interrupted/blocked executor may still have live work. Require operator inspection.
                if previous["status"] in {"running","blocked","interrupted"}:ended=True
            elif not ended:jobs.append((check,key))
        index=None;snapshot=root/"source"
        if jobs:
            materialize(project,candidate,snapshot,max_bytes=plan["max_snapshot_mb"]*1024*1024)
            if plan["git_index"]:index=index_evidence(project,candidate,include_commit=plan.get("git_commit",False))
            if "git_history" in plan:
                index["history"]=prepare_history(folder,jobs[0][1],project,candidate,root/"history.pack",plan["git_history"])
        def run_one(check,key,slot=0,stop=None,shared=()):
            record={"key":key,**receipt_identity(context,check),"status":"running","started_at":now(),"finished_at":None}
            if index is not None and "history" in index:
                record["history"]={k:index["history"][k] for k in HISTORY_SUMMARY}
            save_receipt(folder,key,record)
            name="kikiops-validation-"+uuid.uuid4().hex
            active=mark_active(folder,key,name,slot)
            try:
                execution=executor.run(snapshot,check,name=name,**({"index":index} if index is not None else {}),**({"stop":stop} if stop is not None else {}))
            except BaseException as error:
                save_receipt(folder,key,{**record,"status":"interrupted","finished_at":now(),"detail":"Execution interrupted; inspect local environment"})
                if getattr(error,"cleanup_confirmed",None) is True:
                    active.unlink();sync_directory(folder)
                raise
            if (execution.get("status") not in {"passed","failed","blocked","timeout"} or
                    (execution["status"]=="passed" and (type(execution.get("exit_code")) is not int or execution["exit_code"]!=0 or execution.get("cleanup_confirmed") is not True))):
                execution={"status":"blocked","exit_code":None,"detail":"Invalid executor result; cleanup unconfirmed","cleanup_confirmed":False}
            record={**record,**execution,"finished_at":now()}
            if record["status"]=="timeout" and check["name"] in shared:
                # Not an answer yet, so nothing may find it later if the second look never happens.
                (folder/(key+".json")).unlink();sync_directory(folder)
                record["look_again"]=True
            else:save_receipt(folder,key,record)
            # A marker that stays prevents any later candidate or session until it is reconciled by hand.
            if record.get("cleanup_confirmed") is True:
                active.unlink()
                sync_directory(folder)
            return record
        records={}
        if len(jobs)>1 and "parallel" in plan:records=side_by_side(jobs,plan,run_one)
        else:
            for check,key in jobs:
                records[check["name"]]=run_one(check,key)
                if ends_run(records[check["name"]]):break
        # In plan order, so the answer never depends on which check finished first.
        results=[];ended=False
        for check in selected:
            result=known.get(check["name"]);record=records.get(check["name"])
            if result is None and record is not None:
                result={"name":check["name"],"status":record["status"],"cached":False,"receipt":record["key"],"finished_at":record["finished_at"]}
            if result is None or ended and result["status"] not in ("passed","no_current_pass") or ended and record is not None:
                result={"name":check["name"],"status":"not_run","cached":False}
            results.append(result)
            if record is not None and ends_run(record) or result["status"] in ("running","blocked","interrupted"):ended=True
        report["checks"]=results
        all_passed=all(c["status"]=="passed" for c in results)
        report["status"]=("full_passed" if report["mode"]=="full" else "targeted_passed") if all_passed else "incomplete"
        return report
