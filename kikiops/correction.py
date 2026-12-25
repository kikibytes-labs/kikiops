"""Prepare private exact-base regression/correction commits; never execute or publish."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import tempfile
import time

from . import proposal
from .config import integer
from .defects import validate_approval
from .github import SHA
from .host_security import storage_preflight
from .integration import execution
from .publisher import canonical, materialize_replacements, sha_blob
from .runner import validate

class GitCleanupUnconfirmed(ValueError):
    """An interrupted local Git process group still needs operator inspection."""


MAX_OBJECTS = 200_000
MAX_METADATA = MAX_OBJECTS * 100
GIT_SECONDS = 300
MAX_PREPARED_OBJECTS = MAX_OBJECTS + 2 * proposal.MAX_FILES * 242 + 8
STORE_CONFIG = b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n\tfsync = all\n"
IDENTITY = "KikiOps <kikiops@localhost> 946684800 +0000"


def _git(root, *args, data=None, input_file=None, output=None, limit=MAX_METADATA):
    """Fixed local Git operations, bounded streams and a killable process group."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent",
           "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "protocol.allow=never",
               "-c", "core.fsmonitor=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
               "-c", "core.compression=1", "-c", "core.fsync=all", "-C", str(root), *args]
    result = bytearray(); sizes = {"stdout": 0, "stderr": 0}
    with tempfile.TemporaryFile() as incoming:
        if data is not None:incoming.write(data)
        incoming.seek(0)
        try:
            process = subprocess.Popen(command, env=env, stdin=input_file or incoming,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
            try:
                deadline = time.monotonic() + GIT_SECONDS
                with selectors.DefaultSelector() as streams:
                    streams.register(process.stdout, selectors.EVENT_READ, "stdout")
                    streams.register(process.stderr, selectors.EVENT_READ, "stderr")
                    while streams.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:raise ValueError("Local Git preparation timed out")
                        for key, _ in streams.select(min(remaining, 0.2)):
                            chunk = os.read(key.fileobj.fileno(), 65536)
                            if not chunk:
                                streams.unregister(key.fileobj);continue
                            kind = key.data; sizes[kind] += len(chunk)
                            if sizes[kind] > (limit if kind == "stdout" else 65536):
                                raise ValueError("Local Git preparation exceeded its output bound")
                            if kind == "stdout":
                                if output is None:result.extend(chunk)
                                else:output.write(chunk)
                code = process.wait(timeout=max(0.01, deadline-time.monotonic()))
                if code:raise ValueError("Required local Git evidence unavailable or corrupt")
            except BaseException:
                cleanup_error = False
                try:os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:pass
                except OSError:cleanup_error = True
                try:process.wait(timeout=10)
                except (OSError, subprocess.TimeoutExpired):cleanup_error = True
                if cleanup_error:
                    raise GitCleanupUnconfirmed("Local Git cleanup unconfirmed; inspection required") from None
                raise
            finally:
                process.stdout.close();process.stderr.close()
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Local Git preparation unavailable or timed out") from None
    return bytes(result) if output is None else sizes["stdout"]


def _base(project):
    value = _git(project.path, "rev-parse", "--verify", "refs/heads/" + project.base + "^{commit}", limit=64).decode().strip()
    if not SHA.fullmatch(value):raise ValueError("Exact local base required")
    return value


def _inventory(root, base, max_bytes):
    if _git(root, "rev-parse", "--is-shallow-repository", limit=64).strip() != b"false":
        raise ValueError("Complete non-shallow base history required")
    paths = _git(root, "rev-parse", "--git-path", "objects", "--git-path", "info/grafts",
                 "--git-path", "kikiops-index-only", limit=16000).splitlines()
    if len(paths) != 3:raise ValueError("Local object storage unavailable")
    objects, grafts, marker = [Path(os.fsdecode(p)) if Path(os.fsdecode(p)).is_absolute()
                              else root/Path(os.fsdecode(p)) for p in paths]
    if (grafts.exists() or grafts.is_symlink() or marker.exists() or marker.is_symlink()
            or (objects/"info/alternates").exists() or (objects/"info/alternates").is_symlink()
            or any((objects/"pack").glob("*.promisor"))):
        raise ValueError("Borrowed, partial or index-only history cannot prepare candidates")
    # --get-regexp returns 1 for no match; --list is bounded and values never escape.
    settings = _git(root, "config", "--local", "--name-only", "--list", limit=64000).decode().splitlines()
    if any(key.lower() == "extensions.partialclone" or
           (key.lower().startswith("remote.") and key.lower().endswith(".promisor")) for key in settings):
        raise ValueError("Partial clone history cannot prepare candidates")
    raw = _git(root, "rev-list", "--objects", "--no-object-names", base, "--", limit=MAX_OBJECTS*41)
    objects = raw.decode("ascii").splitlines()
    if (not objects or len(objects)>MAX_OBJECTS or len(set(objects))!=len(objects)
            or any(not SHA.fullmatch(oid) for oid in objects)):
        raise ValueError("Reachable base object inventory exceeds bounds or is incomplete")
    objects.sort(); request = "".join(oid+"\n" for oid in objects).encode("ascii")
    rows = _git(root, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)", data=request).splitlines()
    if len(rows) != len(objects):raise ValueError("Incomplete reachable object metadata")
    total = 0
    for oid, row in zip(objects, rows):
        parts = row.decode("ascii").split()
        if (len(parts)!=3 or parts[0]!=oid or parts[1] not in ("commit","tree","blob","tag")
                or not parts[2].isdigit()):
            raise ValueError("Missing or invalid reachable object")
        total += int(parts[2])
        if total > max_bytes:raise ValueError("Reachable base objects exceed approved unpacked byte limit")
    return {"count": len(objects), "unpacked_bytes": total,
            "digest": proposal.digest(b"\n".join(rows)+b"\n")}, request


def _evidence(queue, config, project, author_task, regression_paths):
    if (config.projects.get(project.name)!=project or config.state.resolve()!=queue.state.resolve()
            or project.defect_policy!="evidence_backed_proposals" or "reviewer" not in project.roles):
        raise ValueError("Configured evidence-backed correction policy required")
    regression_paths = proposal.check_scope(regression_paths)
    with queue.transaction():
        author, author_run = execution(queue, author_task)
        payload = json.loads(author["payload"]); result = json.loads(author["result"])
        manifest = result.get("proposal")
        if (author["project"]!=project.name or author["role"]=="reviewer" or author["role"] not in project.roles
                or author["status"]!="waiting_owner" or set(payload)!={"kind","head","paths","defect"}
                or payload["kind"]!="defect_proposal" or not isinstance(manifest,dict)
                or manifest.get("author_task")!=author_task or manifest.get("head")!=payload["head"]
                or manifest.get("paths")!=proposal.check_scope(payload["paths"])
                or manifest.get("defect")!=payload["defect"]):
            raise ValueError("Exact completed defect author proposal required")
        validate({key:value for key,value in result.items() if key!="proposal"})
        approved = validate_approval(project.name,payload["head"],payload["paths"],payload["defect"])
        if approved["role"]!=author["role"]:raise ValueError("Defect role changed")
        key = "proposal-review:"+str(author_task)+":"+manifest["digest"]
        review = queue.db.execute("SELECT id FROM tasks WHERE project=? AND dedupe=? AND role='reviewer'",
                                  (project.name,key)).fetchone()
        if not review:raise ValueError("Independent proposal review missing")
        review, review_run = execution(queue,review["id"])
        report = validate(json.loads(review["result"]))
        if (review["status"]!="complete" or review["id"]==author_task or report["status"]!="complete"
                or report["risk"]!="LOW" or report["findings"]
                or author_run["id"]==review_run["id"] or author_run["finished"]>review_run["started"]
                or json.loads(review["payload"])!={"kind":"proposal_review","proposal":manifest,"author_task":author_task}):
            raise ValueError("Separate completed LOW review without findings required")
        identity = {"controller_id":queue.control("controller_id"), "author_task":author_task,
                    "author_execution":author_run["id"],"author_result_digest":author_run["result_digest"],
                    "review_task":review["id"],"review_execution":review_run["id"],
                    "review_result_digest":review_run["result_digest"]}
    base = _base(project)
    if base!=manifest["head"]:raise ValueError("Current base differs from approved defect")
    patch = proposal.load_verified(config.state,manifest,project.name)
    originals = proposal.read_scoped(project,base,manifest["paths"],_git)
    if {name:proposal.digest(value.encode()) for name,value in originals.items()}!=manifest["originals"]:
        raise ValueError("Exact proposal originals changed")
    replacements = materialize_replacements(originals,patch)
    changed = {item["path"] for item in replacements}
    if not set(regression_paths)<changed:
        raise ValueError("Nonempty changed regression subset and separate correction required")
    plan = {"schema":1,"project":project.name,"repository":project.repository,"source":str(project.path.resolve()),
            "base_branch":project.base,"base":base,**identity,"proposal_digest":manifest["digest"],
            "manifest_digest":proposal.digest(canonical(manifest)),"regression_paths":regression_paths,
            "replacements":{item["path"]:sha_blob(item["replacement"]) for item in replacements}}
    return plan, replacements


def _directory(path, *, create=False):
    if create:path.mkdir(mode=0o700,exist_ok=True)
    info=path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise ValueError("Correction storage must be a private owned directory")


def _read_bytes(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
                or info.st_mode&0o077 or info.st_size>32000):
            raise ValueError("Invalid private correction record")
        with os.fdopen(fd,"rb",closefd=False) as handle:return handle.read(32001)
    finally:os.close(fd)


def _read(path):
    return json.loads(_read_bytes(path))


def _fsync(path):
    fd=os.open(path,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def _write(path, data):
    fd,name=tempfile.mkstemp(prefix=".correction-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as handle:
            handle.write(data);handle.flush();os.fsync(handle.fileno())
        os.replace(name,path);_fsync(path.parent)
    finally:
        if os.path.exists(name):os.unlink(name)


def _save(path, value):
    _write(path,canonical(value))


@contextmanager
def _lock(path):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077):
            raise ValueError("Invalid correction operation lock")
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError("Correction preparation already in progress") from None
        yield
    finally:os.close(fd)


def _import_base(source, store, base, inventory, objects, max_bytes):
    _git(store.parent,"init","--bare","--template=",str(store),limit=16000)
    _write(store/"config",STORE_CONFIG)
    # Index the one bounded pack in place; --stdin would write a second copy.
    staged_pack=store.parent/"base.pack";staged_index=store.parent/"base.idx"
    fd=os.open(staged_pack,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w+b") as pack:
        _git(source,"pack-objects","--stdout","--no-reuse-delta","--no-reuse-object","--window=0","--threads=1",
             data=objects,output=pack,limit=max_bytes)
        pack.flush();os.fsync(pack.fileno());pack.seek(-20,os.SEEK_END)
        checksum=pack.read(20).hex()
    _fsync(store.parent)
    pack_hash=_git(store,"index-pack","--strict","-o",str(staged_index),str(staged_pack),limit=64).decode().strip()
    if not SHA.fullmatch(pack_hash) or pack_hash!=checksum:
        raise ValueError("Imported pack checksum differs from its validated identity")
    _fsync(staged_index)
    target=store/"objects/pack"/f"pack-{pack_hash}"
    os.rename(staged_pack,target.with_suffix(".pack"))
    os.rename(staged_index,target.with_suffix(".idx"))
    _fsync(target.parent);_fsync(store.parent)
    _git(store,"fsck","--full","--strict","--no-reflogs","--no-dangling",base)
    copied,_=_inventory(store,base,max_bytes)
    if copied!=inventory:raise ValueError("Imported base graph differs from approved inventory")


def _commit(store, base, changes, label, plan_digest):
    # The disposable bare repository alone owns this temporary index.
    _git(store,"read-tree",base)
    for item in changes:
        oid=_git(store,"hash-object","-w","--stdin",data=item["replacement"].encode(),limit=64).decode().strip()
        if oid!=sha_blob(item["replacement"]):raise ValueError("Replacement blob identity changed")
        _git(store,"update-index","--add","--cacheinfo","100644,"+oid+","+item["path"],limit=64)
    tree=_git(store,"write-tree",limit=64).decode().strip()
    if not SHA.fullmatch(tree):raise ValueError("Invalid candidate tree")
    content=(f"tree {tree}\nparent {base}\nauthor {IDENTITY}\ncommitter {IDENTITY}\n\n"
             f"KikiOps {label} candidate {plan_digest}\n").encode()
    oid=_git(store,"hash-object","-t","commit","-w","--stdin",data=content,limit=64).decode().strip()
    if not SHA.fullmatch(oid):raise ValueError("Invalid candidate commit")
    return oid,tree


def _store_shape(store, plan):
    _directory(store)
    if _read_bytes(store/"config")!=STORE_CONFIG:
        raise ValueError("Prepared Git configuration changed")
    head=store/"HEAD"
    info=head.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
            or info.st_size>300 or head.read_bytes()!=f"ref: refs/heads/{plan['base_branch']}\n".encode()):
        raise ValueError("Prepared HEAD changed")
    if set(path.name for path in store.iterdir())!={"HEAD","config","objects","refs"}:
        raise ValueError("Unexpected prepared Git storage entries")
    count=0
    for root,dirs,files in os.walk(store,followlinks=False):
        for name in dirs+files:
            count+=1
            if count>MAX_PREPARED_OBJECTS+1000:raise ValueError("Prepared storage file count exceeds bound")
            info=(Path(root)/name).lstat()
            if (info.st_uid!=os.getuid() or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    or (stat.S_ISREG(info.st_mode) and info.st_nlink!=1)):
                raise ValueError("Prepared storage contains borrowed or redirected objects")


def _verify(store, plan, plan_digest, receipt):
    _store_shape(store,plan)
    fields={"schema","plan_digest","path","base","regression_candidate","regression_tree",
            "correction_candidate","correction_tree","tests_executed","publication_authorized"}
    if (not isinstance(receipt,dict) or set(receipt)!=fields or receipt["schema"]!=1
            or receipt["plan_digest"]!=plan_digest or receipt["path"]!=str(store) or receipt["base"]!=plan["base"]
            or receipt["tests_executed"] is not False or receipt["publication_authorized"] is not False
            or any(not isinstance(receipt[key],str) or not SHA.fullmatch(receipt[key]) for key in
                   ("regression_candidate","regression_tree","correction_candidate","correction_tree"))):
        raise ValueError("Correction completion identity changed")
    _git(store,"fsck","--full","--strict","--no-reflogs","--no-dangling",
         receipt["regression_candidate"],receipt["correction_candidate"])
    inventory,_=_inventory(store,plan["base"],plan["max_object_mb"]*1024*1024)
    if inventory!=plan["objects"]:raise ValueError("Prepared base graph changed")
    expected_refs={"refs/heads/"+plan["base_branch"]:plan["base"],
                   "refs/kikiops/regression":receipt["regression_candidate"],
                   "refs/kikiops/correction":receipt["correction_candidate"]}
    refs=_git(store,"for-each-ref","--format=%(refname) %(objectname)",limit=16000).decode().splitlines()
    if refs!=[name+" "+oid for name,oid in sorted(expected_refs.items())]:
        raise ValueError("Prepared refs changed or acquired unauthorized entries")
    reachable=set(_git(store,"rev-list","--objects","--no-object-names",receipt["regression_candidate"],
                       receipt["correction_candidate"],"--",limit=MAX_PREPARED_OBJECTS*41).splitlines())
    all_objects=_git(store,"cat-file","--batch-all-objects","--batch-check=%(objectname)",
                     limit=MAX_PREPARED_OBJECTS*41).splitlines()
    if len(all_objects)!=len(set(all_objects)) or set(all_objects)!=reachable:
        raise ValueError("Prepared object inventory differs from the exact candidate graph")
    for label in ("regression","correction"):
        oid=receipt[label+"_candidate"];tree=receipt[label+"_tree"]
        expected=(f"tree {tree}\nparent {plan['base']}\nauthor {IDENTITY}\ncommitter {IDENTITY}\n\n"
                  f"KikiOps {label} candidate {plan_digest}\n").encode()
        if _git(store,"cat-file","commit",oid,limit=16000)!=expected:
            raise ValueError("Prepared candidate no longer matches its immutable commit")
        changed=_git(store,"diff-tree","--no-commit-id","--name-only","--no-renames","-r","-z",
                     plan["base"],oid,"--",limit=16000).decode().split("\0")[:-1]
        names=plan["regression_paths"] if label=="regression" else sorted(plan["replacements"])
        if changed!=names:raise ValueError("Prepared candidate changed paths outside its exact scope")
        for name in names:
            expected=f"100644 blob {plan['replacements'][name]}\t{name}\0".encode()
            if _git(store,"ls-tree","-z",oid,"--",name,limit=1024)!=expected:
                raise ValueError("Prepared regression or correction bytes changed")


def _completed(operation,plan,plan_digest):
    _directory(operation)
    if _read(operation/"intent.json")!={"schema":1,"plan":plan,"plan_digest":plan_digest}:
        raise ValueError("Correction preparation identity changed; inspection required")
    receipt_path=operation/"receipt.json"
    if not receipt_path.exists():raise ValueError("Interrupted or incomplete correction preparation; inspection required")
    receipt=_read(receipt_path);_verify(operation/"objects.git",plan,plan_digest,receipt)
    return receipt


def inspect_candidates(queue,config,project,author_task,regression_paths,preparation_digest,*,max_object_mb=1024):
    """Verify an existing completion without claiming or preparing any operation."""
    preview=prepare_candidates(queue,config,project,author_task,regression_paths,max_object_mb=max_object_mb)
    plan=preview["plan"];plan_digest=preview["plan_digest"]
    if preparation_digest!=plan_digest:raise ValueError("Exact current correction preparation required")
    try:
        state=queue.state.resolve();_directory(state)
        if state==project.path.resolve() or project.path.resolve() in state.parents:
            raise ValueError("Correction state cannot be in the managed checkout")
        folder=state/"corrections";_directory(folder)
        receipt=_completed(folder/plan_digest,plan,plan_digest)
        current,_=_evidence(queue,config,project,author_task,regression_paths)
        if current!={k:v for k,v in plan.items() if k not in ("max_object_mb","max_objects","objects")}:
            raise ValueError("Correction authorization changed during inspection")
        return receipt
    except (OSError,UnicodeError,json.JSONDecodeError):
        raise ValueError("Completed correction evidence unavailable; inspect privately") from None


def prepare_candidates(queue,config,project,author_task,regression_paths,*,max_object_mb=1024,
                       execute=False,approved_digest=None):
    """Preview exact immutable inputs, or prepare explicitly approved local-only siblings."""
    integer(max_object_mb,1,3072,"max_object_mb")
    if type(execute) is not bool:raise ValueError("Explicit execution boolean required")
    try:
        plan,replacements=_evidence(queue,config,project,author_task,regression_paths)
        inventory,objects=_inventory(project.path,plan["base"],max_object_mb*1024*1024)
        plan.update(max_object_mb=max_object_mb,max_objects=MAX_OBJECTS,objects=inventory)
        plan_digest=proposal.digest(canonical(plan))
        if not execute:return {"plan":plan,"plan_digest":plan_digest}
        if approved_digest!=plan_digest:raise ValueError("Exact current candidate plan approval required")
        state=queue.state.resolve();_directory(state)
        if state==project.path.resolve() or project.path.resolve() in state.parents:
            raise ValueError("Correction state cannot be in the managed checkout")
        folder=state/"corrections";_directory(folder,create=True)
        with _lock(folder/(plan_digest+".lock")):
            operation=folder/plan_digest
            if operation.exists() or operation.is_symlink():
                return _completed(operation,plan,plan_digest)
            # One pack, its worst-case v2 index and object-ID input, plus metadata.
            # This observes this filesystem only; VM hosts need a separate reserve check.
            storage_preflight(state,required_bytes=max_object_mb*1024*1024+inventory["count"]*81+1072+2*proposal.MAX_PATCH,
                              allocation_units=inventory["count"]+32)
            current,_=_evidence(queue,config,project,author_task,regression_paths)
            if current!={k:v for k,v in plan.items() if k not in ("max_object_mb","max_objects","objects")}:
                raise ValueError("Correction authorization changed before preparation")
            operation.mkdir(mode=0o700);_fsync(folder)
            _save(operation/"intent.json",{"schema":1,"plan":plan,"plan_digest":plan_digest})
            store=operation/"objects.git"
            _import_base(project.path,store,plan["base"],inventory,objects,max_object_mb*1024*1024)
            store.chmod(0o700)
            red,red_tree=_commit(store,plan["base"],[item for item in replacements if item["path"] in plan["regression_paths"]],"regression",plan_digest)
            green,green_tree=_commit(store,plan["base"],replacements,"correction",plan_digest)
            (store/"index").unlink()
            _git(store,"symbolic-ref","HEAD","refs/heads/"+plan["base_branch"],limit=64)
            for name,oid in (("refs/heads/"+plan["base_branch"],plan["base"]),
                             ("refs/kikiops/regression",red),("refs/kikiops/correction",green)):
                _git(store,"update-ref",name,oid,"0"*40,limit=64)
            receipt={"schema":1,"plan_digest":plan_digest,"path":str(store),"base":plan["base"],
                     "regression_candidate":red,"regression_tree":red_tree,
                     "correction_candidate":green,"correction_tree":green_tree,
                     "tests_executed":False,"publication_authorized":False}
            _verify(store,plan,plan_digest,receipt)
            current,_=_evidence(queue,config,project,author_task,regression_paths)
            if current!={k:v for k,v in plan.items() if k not in ("max_object_mb","max_objects","objects")}:
                raise ValueError("Correction authorization changed during preparation; inspection required")
            _save(operation/"receipt.json",receipt)
            return receipt
    except (OSError,UnicodeError,json.JSONDecodeError):
        raise ValueError("Correction storage or evidence unavailable; inspect privately before retry") from None


def continuation_plan(queue,config,project_name,author_task,regression_paths,*,max_object_mb=1024):
    """Bind one operator-authorized author task to bounded local continuation."""
    from .store import task_input_digest
    from .validation_queue import project_plan,project_binding
    integer(author_task,1,2**63-1,"author_task")
    integer(max_object_mb,1,3072,"max_object_mb")
    project=config.projects.get(project_name)
    if (not project or project.defect_policy!="evidence_backed_proposals" or "reviewer" not in project.roles
            or config.state.resolve()!=queue.state.resolve() or not config.local_validation_queue_enabled):
        raise ValueError("Explicit correction policy and local validation queue required")
    row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(author_task,)).fetchone()
    if (not row or row["project"]!=project_name or row["role"]=="reviewer" or row["role"] not in project.roles
            or row["status"] not in ("ready","running","waiting_owner")):
        raise ValueError("Pending scoped correction author required")
    payload=json.loads(row["payload"])
    if set(payload)!={"kind","head","paths","defect"} or payload["kind"]!="defect_proposal":
        raise ValueError("Explicit exact defect task required; notes are not correction authority")
    approved=validate_approval(project.name,payload["head"],payload["paths"],payload["defect"])
    paths=proposal.check_scope(regression_paths)
    if approved["role"]!=row["role"] or not set(paths)<set(proposal.check_scope(payload["paths"])):
        raise ValueError("Separate regression and correction scopes required")
    if _base(project)!=payload["head"]:raise ValueError("Correction base changed")
    plan=project_plan(config,project)
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Explicit local validation plan and isolated host required")
    value={"schema":1,"controller_id":queue.control("controller_id"),"project":project_name,
           "project_binding":project_binding(project),"author_task":author_task,
           "author_input_digest":task_input_digest(dict(row)),"regression_paths":paths,
           "max_object_mb":max_object_mb,"validation_plan_digest":proposal.digest(canonical(plan))}
    return {"plan":value,"plan_digest":proposal.digest(canonical(value))}


def _current_continuation(queue,config,approved):
    current=continuation_plan(queue,config,approved["project"],approved["author_task"],
                             approved["regression_paths"],max_object_mb=approved["max_object_mb"])
    if current["plan"]!=approved:raise ValueError("Correction continuation approval changed")
    return config.projects[approved["project"]]


def enroll_continuation(queue,config,plan,approved_digest):
    """Explicit admission only: no candidates, model calls or test execution."""
    if not isinstance(plan,dict) or proposal.digest(canonical(plan))!=approved_digest:
        raise ValueError("Exact continuation digest approval required")
    _current_continuation(queue,config,plan)
    with queue.transaction():
        _current_continuation(queue,config,plan)
        row=queue.db.execute("SELECT approval FROM correction_continuations WHERE author_task=?",(plan["author_task"],)).fetchone()
        if row:
            if json.loads(row["approval"])!=plan:raise ValueError("Existing continuation approval cannot be replaced")
            return False
        queue.db.execute("INSERT INTO correction_continuations VALUES(?,?,'enrolled',NULL,?)",
                         (plan["author_task"],canonical(plan).decode(),time.time()))
        queue.event("continuation_enrolled","Exact correction-to-validation continuation approved",plan["author_task"])
        return True


def _continuation_state(queue,author_task,status,result):
    with queue.transaction():
        queue.db.execute("UPDATE correction_continuations SET status=?,result=?,updated=? WHERE author_task=?",
                         (status,canonical(result).decode(),time.time(),author_task))
        queue.event("correction_continuation",status,author_task)


def _review_pending(queue,author_task):
    author=queue.db.execute("SELECT status,result FROM tasks WHERE id=?",(author_task,)).fetchone()
    if author["status"] in ("ready","running"):return True
    manifest=json.loads(author["result"] or "{}").get("proposal")
    if not isinstance(manifest,dict):raise ValueError("Author produced no correction proposal")
    key="proposal-review:"+str(author_task)+":"+manifest["digest"]
    review=queue.db.execute("SELECT status FROM tasks WHERE dedupe=?",(key,)).fetchone()
    if not review:raise ValueError("Independent review missing")
    if review["status"] in ("ready","running"):return True
    if review["status"]!="complete":raise ValueError("Independent review requires inspection")
    return False


def _continuation_job(queue,config,approved,result,variant):
    from .validation_queue import _correction_context
    from .local_validation import digest
    _,_,expected=_correction_context(queue,config,approved["project"],approved["author_task"],
        approved["regression_paths"],result["preparation_digest"],variant=variant,max_object_mb=approved["max_object_mb"])
    row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(result[variant+"_task"],)).fetchone()
    actual=json.loads(row["payload"]) if row else {}
    # Explicit operator retry retains the original queue identity and authority.
    if actual.get("retry_failed") is True:actual={**actual,"retry_failed":False}
    if (not row or row["project"]!=approved["project"] or row["role"]!="reviewer"
            or row["dedupe"]!="local-validation:"+digest(expected) or actual!=expected):
        raise ValueError("Existing correction validation task differs from approved continuation")
    return row


def recover_continuations(queue,config):
    """Reconcile interrupted inspection/preparation before ANY dispatch."""
    rows=queue.db.execute("SELECT * FROM correction_continuations WHERE status IN ('inspecting','preparing')").fetchall()
    for row in rows:
        result=json.loads(row["result"] or "{}")
        if row["status"]=="inspecting":
            queue.pause("Interrupted correction inspection; verify process cleanup before resuming",recovery=True)
            _continuation_state(queue,row["author_task"],"inspection_interrupted",result)
            continue
        # Recovery inspection also launches bounded Git processes. Journal it
        # before reading source so a second crash cannot bypass cleanup.
        _continuation_state(queue,row["author_task"],"inspecting",{**result,"resume_status":"preparing"})
        try:
            approved=json.loads(row["approval"])
            project=_current_continuation(queue,config,approved)
            inspect_candidates(queue,config,project,row["author_task"],approved["regression_paths"],
                               result["preparation_digest"],max_object_mb=approved["max_object_mb"])
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,subprocess.SubprocessError):
            queue.pause("Interrupted correction preparation; verify process cleanup and private evidence",recovery=True)
            _continuation_state(queue,row["author_task"],"blocked",{**result,"publication_authorized":False,
                "summary":"Interrupted preparation requires inspection; no automatic retry"})
        else:_continuation_state(queue,row["author_task"],"prepared",result)


def advance_continuations(queue,config):
    """Called only under the executing controller lock; never invokes a model."""
    from .validation_queue import enqueue_correction_validation,project_plan,compact
    recover_continuations(queue,config)
    if not config.local_validation_queue_enabled or queue.control("paused")=="1":return
    rows=queue.db.execute("SELECT * FROM correction_continuations WHERE status IN "
        "('enrolled','prepared','validating') ORDER BY updated,author_task LIMIT 16").fetchall()
    for row in rows:
        approved=json.loads(row["approval"]);author_task=row["author_task"]
        status=row["status"];result=json.loads(row["result"] or "{}")
        # Rotate pending work without launching Git or repeatedly probing snapshots.
        queue.db.execute("UPDATE correction_continuations SET updated=? WHERE author_task=?",(time.time(),author_task))
        try:
            project=config.projects.get(approved["project"])
            if not project or project.defect_policy!="evidence_backed_proposals":
                raise ValueError("Correction policy no longer enabled")
            if status=="enrolled" and _review_pending(queue,author_task):continue
            if status=="validating":
                states=[queue.db.execute("SELECT status FROM tasks WHERE id=?",(result[v+"_task"],)).fetchone()
                        for v in ("regression","correction")]
                if any(r and r["status"] in ("ready","running") for r in states):continue
            _continuation_state(queue,author_task,"inspecting",{**result,"resume_status":status})
            project=_current_continuation(queue,config,approved)
            args=(queue,config,project,author_task,approved["regression_paths"])
            options={"max_object_mb":approved["max_object_mb"]}
            if status=="enrolled":
                preview=prepare_candidates(*args,**options)
                result={"preparation_digest":preview["plan_digest"],"publication_authorized":False}
                _continuation_state(queue,author_task,"preparing",result);status="preparing"
                # Only this uninterrupted stack starts preparation. Recovery may
                # inspect its receipt, never repeat an incomplete import.
                prepare_candidates(*args,**options,execute=True,approved_digest=preview["plan_digest"])
                status="prepared"
                _continuation_state(queue,author_task,"inspecting",{**result,"resume_status":status})
            if status=="prepared":
                for variant in ("regression","correction"):
                    _current_continuation(queue,config,approved)
                    task,_=enqueue_correction_validation(queue,config,project.name,author_task,
                        approved["regression_paths"],result["preparation_digest"],approved["validation_plan_digest"],
                        variant=variant,max_object_mb=approved["max_object_mb"])
                    result[variant+"_task"]=task
                    _continuation_job(queue,config,approved,result,variant)
                    _continuation_state(queue,author_task,"inspecting",{**result,"resume_status":status})
                _continuation_state(queue,author_task,"validating",result)
            elif status=="validating":
                plan=project_plan(config,project)
                for variant in ("regression","correction"):
                    task=_continuation_job(queue,config,approved,result,variant)
                    report=json.loads(task["result"] or "{}").get("local_validation")
                    payload=json.loads(task["payload"])
                    compact(report,plan,project,payload["candidate"],payload["base"],evidence_only=False)
                # Finished means observations exist, not an expected assertion
                # failure, passing correction, or permission to publish/merge.
                _continuation_state(queue,author_task,"validation_finished",result)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,subprocess.SubprocessError) as error:
            if status=="preparing" or isinstance(error,GitCleanupUnconfirmed):
                queue.pause("Correction preparation/inspection cleanup requires verification",recovery=True)
            _continuation_state(queue,author_task,"blocked",{**result,"publication_authorized":False,
                "summary":"Correction continuation requires private inspection; no automatic retry"})
        if queue.control("paused")=="1":return
