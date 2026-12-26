"""Owner-defined local validation planning, exact-evidence reuse and execution."""
from __future__ import annotations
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
import time
import uuid
from . import __version__

from .config import NAME, integer
from .host_security import private_metadata
from .local_executor import LocalDocker
from .store import private_state
from .privacy import findings
from .validation_snapshot import (candidate_paths, materialize, index_evidence, history_evidence,
                                  validate_history_limits, HISTORY_SUMMARY)

SCHEMA=1
IMAGE=re.compile(r"^sha256:[0-9a-f]{64}$")
WORKSPACE_CLAIM="workspace.json"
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


def validate_plan(raw, project):
    required={"schema","enabled","isolated_host_acknowledged","project","docker_socket","image_id",
              "environment_epoch","cache_hours","max_snapshot_mb","resources","full_paths","checks"}
    optional={"workspace_exec","git_index","git_commit","git_history","known_gaps","quick_checks"}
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
    limits=raw["resources"]
    if not isinstance(limits,dict) or set(limits)!={"cpus","memory_mb","pids","workspace_mb"}:
        raise ValueError("Explicit local resource limits required")
    integer(limits["cpus"],1,8,"cpus")
    integer(limits["memory_mb"],256,16384,"memory_mb")
    integer(limits["pids"],16,512,"pids")
    integer(limits["workspace_mb"],64,8192,"workspace_mb")
    if raw["max_snapshot_mb"]>=limits["workspace_mb"] or limits["workspace_mb"]>=limits["memory_mb"]:
        raise ValueError("Snapshot limit must be below workspace limit, which must be below memory limit")
    if "git_history" in raw and raw["max_snapshot_mb"]+raw["git_history"]["max_pack_mb"]>=limits["workspace_mb"]:
        raise ValueError("Snapshot and history pack limits together must be below workspace limit")
    raw={**raw,"full_paths":paths(raw["full_paths"])}
    checks=raw["checks"]
    if not isinstance(checks,list) or not 1<=len(checks)<=20:
        raise ValueError("Provide one to twenty owner-approved checks")
    seen=set();parsed=[]
    for check in checks:
        if not isinstance(check,dict) or set(check)!={"name","argv","timeout_seconds","paths"}:
            raise ValueError("Invalid check definition")
        name=check["name"];argv=check["argv"]
        if not isinstance(name,str) or not NAME.fullmatch(name) or name in seen:
            raise ValueError("Invalid/duplicate check name")
        seen.add(name)
        if (not isinstance(argv,list) or not 1<=len(argv)<=60 or
                any(not isinstance(arg,str) or len(arg)>4096 or "\0" in arg for arg in argv) or
                not argv[0].startswith("/") or argv[0].startswith("//")):
            raise ValueError("Owner-defined argv with an absolute in-container executable required")
        integer(check["timeout_seconds"],1,3600,"check timeout")
        parsed.append({**check,"paths":paths(check["paths"])})
    # Avoid accidentally approving a configuration that only runs on optional paths.
    if not any(not check["paths"] for check in parsed):
        raise ValueError("At least one always-run core check is required")
    if sum(c["timeout_seconds"] for c in parsed)>7200:
        raise ValueError("Total suite timeout exceeds two-hour maximum")
    if "quick_checks" in raw:
        # Only these run before a pull request. The exact merge candidate always gets every check.
        quick=raw["quick_checks"]
        if not isinstance(quick,list) or not quick or any(not isinstance(name,str) for name in quick) or len(set(quick))!=len(quick) or not set(quick)<=seen:
            raise ValueError("Quick checks must be distinct names of checks in this plan")
        raw={k:v for k,v in raw.items() if k!="quick_checks"}
        if len(quick)<len(parsed):raw["quick_checks"]=[check["name"] for check in parsed if check["name"] in quick]
    return {**raw,"checks":parsed}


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
    if not targeted or not includes_base or not changed:
        return plan["checks"],"full"
    selectors=[s for c in plan["checks"] for s in c["paths"]]
    for name in changed:
        if sensitive_path(name) or any(matches(name,s) for s in plan["full_paths"]) or not any(matches(name,s) for s in selectors):
            return plan["checks"],"full"
    chosen=[c for c in plan["checks"] if not c["paths"] or any(matches(n,s) for n in changed for s in c["paths"])]
    return chosen,"full" if len(chosen)==len(plan["checks"]) else "targeted"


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
    active=folder/"active.json"
    if active.exists() or active.is_symlink():
        raise ValueError("Previous local container cleanup is unconfirmed; inspect private validation/active.json before resuming")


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


def mark_active(folder, key, name):
    path=folder/"active.json"
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as f:
        f.write(canonical({"key":key,"container":name,"started_at":time.time()}))
        f.flush();os.fsync(f.fileno())
    sync_directory(folder)
    return path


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
        mode="full" if len(selected)==len(plan["checks"]) else "targeted"
    return selected,{"schema":SCHEMA,"project":project.name,"candidate":candidate,"base":base,
                     "includes_supplied_base":includes,"plan_digest":digest(plan),"mode":mode,
                     "changed_path_count":len(changed),"checks":[{"name":c["name"],"status":"planned"} for c in selected],
                     "status":"planned","merge_authorized":False,"github_checks_verified":False}


def run_local(project, state, plan, candidate, base=None, *, targeted=False, execute=False,
              retry_failed=False, fresh=False, evidence_only=False, checks=None, executor_factory=LocalDocker, now=time.time):
    plan=validate_plan(plan,project)
    selected,report=plan_run(project,plan,candidate,base,targeted,checks)
    if execute and evidence_only:raise ValueError("Choose execution or evidence-only inspection")
    if (retry_failed or fresh) and not execute:raise ValueError("Retry requires explicit execution")
    if not execute and not evidence_only:return report
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Explicit local execution and isolated-host acknowledgment required")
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
        snapshot=None;index=None;results=[];stop=False
        for check in selected:
            key=digest({**context,"check":check["name"]})
            previous=read_receipt(folder,key)
            if previous and (any(previous.get(k)!=v for k,v in context.items()) or previous.get("check")!=check["name"]):
                raise ValueError("Validation receipt identity mismatch")
            when=now()
            if previous and not fresh and previous["status"]=="passed" and type(previous.get("exit_code")) is int and previous["exit_code"]==0 and previous.get("cleanup_confirmed") is True and previous["finished_at"] is not None and 0<=when-previous["finished_at"]<=plan["cache_hours"]*3600:
                results.append({"name":check["name"],"status":"passed","cached":True,"receipt":key,"finished_at":previous["finished_at"]})
                continue
            if evidence_only:
                results.append({"name":check["name"],"status":"no_current_pass","cached":False})
                continue
            if stop:
                results.append({"name":check["name"],"status":"not_run","cached":False})
                continue
            if previous and previous["status"] in BAD_STATUSES and not (retry_failed or fresh):
                results.append({"name":check["name"],"status":previous["status"],"cached":True,"receipt":key})
                # An interrupted/blocked executor may still have live work. Require operator inspection.
                if previous["status"] in {"running","blocked","interrupted"}:stop=True
                continue
            if snapshot is None:
                snapshot=root/"source"
                materialize(project,candidate,snapshot,max_bytes=plan["max_snapshot_mb"]*1024*1024)
                if plan["git_index"]:index=index_evidence(project,candidate,include_commit=plan.get("git_commit",False))
                if "git_history" in plan:
                    index["history"]=prepare_history(folder,key,project,candidate,root/"history.pack",plan["git_history"])
            record={"key":key,**context,"check":check["name"],"status":"running","started_at":when,"finished_at":None}
            if index is not None and "history" in index:
                record["history"]={k:index["history"][k] for k in HISTORY_SUMMARY}
            save_receipt(folder,key,record)
            name="kikiops-validation-"+uuid.uuid4().hex
            active=mark_active(folder,key,name)
            try:
                execution=executor.run(snapshot,check,name=name,**({"index":index} if index is not None else {}))
            except BaseException as error:
                save_receipt(folder,key,{**record,"status":"interrupted","finished_at":now(),"detail":"Execution interrupted; inspect local environment"})
                if getattr(error,"cleanup_confirmed",None) is True:
                    active.unlink();sync_directory(folder)
                raise
            if (execution.get("status") not in {"passed","failed","blocked","timeout"} or
                    (execution["status"]=="passed" and (type(execution.get("exit_code")) is not int or execution["exit_code"]!=0 or execution.get("cleanup_confirmed") is not True))):
                execution={"status":"blocked","exit_code":None,"detail":"Invalid executor result; cleanup unconfirmed","cleanup_confirmed":False}
            record={**record,**execution,"finished_at":now()}
            save_receipt(folder,key,record)
            results.append({"name":check["name"],"status":record["status"],"cached":False,"receipt":key,"finished_at":record["finished_at"]})
            if record.get("cleanup_confirmed") is True:
                active.unlink()
                sync_directory(folder)
            else:
                # Prevent any subsequent candidate/session from starting until manually reconciled.
                stop=True
            if record["status"]=="blocked":stop=True
        report["checks"]=results
        all_passed=all(c["status"]=="passed" for c in results)
        report["status"]=("full_passed" if report["mode"]=="full" else "targeted_passed") if all_passed else "incomplete"
        return report
