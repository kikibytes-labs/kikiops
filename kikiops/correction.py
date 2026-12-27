"""Prepare private exact-base regression/correction commits; never execute or publish."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time

from . import proposal
from .config import integer
from .defects import repaired_checks, validate_approval
from .github import SHA
from .host_security import StorageUnavailable, boot_id, storage_preflight
from .integration import execution
from .publisher import canonical, materialize_replacements, sha_blob
from .runner import validate

class PreparationBusy(ValueError):
    """Another process holds this copy right now."""


class GitCleanupUnconfirmed(ValueError):
    """An interrupted local Git process group still needs operator inspection."""


MAX_OBJECTS = 200_000
MAX_METADATA = MAX_OBJECTS * 100
GIT_SECONDS = 300
GROUP_EXIT_SECONDS = 2
SETTLED_SECONDS = 2
FULL_CHECK_SECONDS = 600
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
                cleanup_error = recheck = False
                try:os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:pass
                except PermissionError:recheck = True
                except OSError:cleanup_error = True
                # A second interruption here also leaves cleanup unconfirmed.
                try:process.wait(timeout=10)
                except BaseException:cleanup_error = True
                if recheck and not cleanup_error:
                    # macOS refuses to signal a group whose members are exiting,
                    # briefly even after its leader is reaped. Only a group that
                    # no longer exists is confirmed; anything else stays an error.
                    gone_by = time.monotonic() + GROUP_EXIT_SECONDS
                    try:
                        while True:
                            try:os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:break
                            except OSError:pass
                            if time.monotonic() >= gone_by:
                                cleanup_error = True;break
                            time.sleep(0.01)
                    except BaseException:cleanup_error = True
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


def _inventory(root, base, max_bytes, *, max_objects=None):
    max_objects = MAX_OBJECTS if max_objects is None else min(max_objects, MAX_OBJECTS)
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
    raw = _git(root, "rev-list", "--objects", "--no-object-names", base, "--", limit=max_objects*41)
    objects = raw.decode("ascii").splitlines()
    if (not objects or len(objects)>max_objects or len(set(objects))!=len(objects)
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


def still_applies(project, manifest, base):
    """Whether a finished patch fits a newer base: same history, and none of its files changed."""
    try:
        _git(project.path,"merge-base","--is-ancestor",manifest["head"],base)
        current=proposal.read_scoped(project,base,sorted(manifest["originals"]),_git)
    except GitCleanupUnconfirmed:raise
    except ValueError:return False
    return {name:proposal.digest(value.encode()) for name,value in current.items()}==manifest["originals"]


def base_allowed(queue, project, author_task, manifest, base):
    """The author's exact base, or a newer one after this controller moved the unchanged patch.

    Every candidate, receipt and publication still binds its own exact base. An interrupted
    move leaves the previous base current for a while, and the patch fits that one too.
    """
    if base==manifest["head"]:return True
    moved=queue.db.execute("SELECT 1 FROM moved_fixes WHERE author_task=?",(author_task,)).fetchone()
    return bool(moved) and still_applies(project,manifest,base)


def _evidence(queue, config, project, author_task, regression_paths):
    if (config.projects.get(project.name)!=project or config.state.resolve()!=queue.state.resolve()
            or project.defect_policy!="evidence_backed_proposals" or "reviewer" not in project.roles):
        raise ValueError("Configured evidence-backed correction policy required")
    regression_paths = proposal.check_scope(regression_paths) if regression_paths else []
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
                or report["risk"] not in ("LOW","MEDIUM") or report["findings"]
                or author_run["id"]==review_run["id"] or author_run["finished"]>review_run["started"]
                or json.loads(review["payload"])!={"kind":"proposal_review","proposal":manifest,"author_task":author_task}):
            raise ValueError("Separate completed LOW or MEDIUM review without findings required")
        identity = {"controller_id":queue.control("controller_id"), "author_task":author_task,
                    "author_execution":author_run["id"],"author_result_digest":author_run["result_digest"],
                    "review_task":review["id"],"review_execution":review_run["id"],
                    "review_result_digest":review_run["result_digest"]}
    base = _base(project)
    if not base_allowed(queue,project,author_task,manifest,base):raise ValueError("Current base differs from approved defect")
    patch = proposal.load_verified(config.state,manifest,project.name)
    originals = proposal.read_scoped(project,base,sorted(manifest["originals"]),_git)
    if {name:proposal.digest(value.encode()) for name,value in originals.items()}!=manifest["originals"]:
        raise ValueError("Exact proposal originals changed")
    replacements = materialize_replacements(originals,patch)
    changed = {item["path"] for item in replacements}
    # A grouped author may leave some offered findings, and their tests, for later.
    regression_paths = [name for name in regression_paths if name in changed]
    # A repair needs no new test: its first candidate is the unchanged base, which already fails.
    if repaired_checks(payload["defect"]):
        if regression_paths or not changed:raise ValueError("A repair changes files and names no separate test")
    elif not regression_paths or not set(regression_paths)<changed:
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
        except BlockingIOError:raise PreparationBusy("Correction preparation already in progress") from None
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


def _store_identity(store):
    """What the file system says about every file and folder of a copy, and when any of them last changed."""
    rows=[];newest=0
    for root,_,files in os.walk(store,followlinks=False):
        for path in (Path(root),*(Path(root)/name for name in files)):
            info=path.lstat();newest=max(newest,info.st_mtime_ns,info.st_ctime_ns)
            rows.append([os.fsencode(path.relative_to(store)).hex(),*(getattr(info,"st_"+k) for k in
                ("dev","ino","mode","uid","gid","nlink","size","mtime_ns","ctime_ns"))])
    return sorted(rows),newest


def _forget_verified(queue,plan_digest):
    queue.db.execute("DELETE FROM control WHERE key=?",("verified_copy:"+plan_digest,))


def _completed(queue,operation,plan,plan_digest):
    _directory(operation)
    if _read(operation/"intent.json")!={"schema":1,"plan":plan,"plan_digest":plan_digest}:
        raise ValueError("Correction preparation identity changed; inspection required")
    receipt_path=operation/"receipt.json"
    if not receipt_path.exists():raise ValueError("Interrupted or incomplete correction preparation; inspection required")
    receipt=_read(receipt_path);store=operation/"objects.git"
    # Reading gigabytes of history again proves nothing new while no file of the copy has changed.
    # Every write changes a file's ctime, which programs cannot set. A very recent one may still share its clock tick.
    identity,newest=_store_identity(store);key="verified_copy:"+plan_digest
    seen=proposal.digest(canonical({"schema":1,"plan_digest":plan_digest,"receipt":receipt,"files":identity}))
    if queue.control(key)==seen:
        _store_shape(store,plan)
        return receipt
    _verify(store,plan,plan_digest,receipt)
    if newest<=time.time_ns()-SETTLED_SECONDS*10**9 and _store_identity(store)[0]==identity:queue.control(key,seen)
    return receipt


def inspect_candidates(queue,config,project,author_task,regression_paths,preparation_digest,*,max_object_mb=1024):
    """Verify an existing completion without claiming or preparing any operation."""
    if not isinstance(preparation_digest,str) or not re.fullmatch(r"[a-f0-9]{64}",preparation_digest):
        raise ValueError("Exact current correction preparation required")
    integer(max_object_mb,1,3072,"max_object_mb")
    try:
        current,_=_evidence(queue,config,project,author_task,regression_paths)
        state=queue.state.resolve();_directory(state)
        if state==project.path.resolve() or project.path.resolve() in state.parents:
            raise ValueError("Correction state cannot be in the managed checkout")
        folder=state/"corrections";_directory(folder);_directory(folder/preparation_digest)
        # The base commit determines its history, so the approved inventory needs no second count in the project.
        # The copy itself is verified against it.
        plan=_read(folder/preparation_digest/"intent.json")["plan"]
        if (proposal.digest(canonical(plan))!=preparation_digest
                or {**current,"max_object_mb":max_object_mb,"max_objects":MAX_OBJECTS,"objects":plan["objects"]}!=plan):
            raise ValueError("Exact current correction preparation required")
        receipt=_completed(queue,folder/preparation_digest,plan,preparation_digest)
        current,_=_evidence(queue,config,project,author_task,regression_paths)
        if current!={k:v for k,v in plan.items() if k not in ("max_object_mb","max_objects","objects")}:
            raise ValueError("Correction authorization changed during inspection")
        return receipt
    except (OSError,UnicodeError,json.JSONDecodeError,KeyError,TypeError):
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
                return _completed(queue,operation,plan,plan_digest)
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



def _copy_unneeded(queue,project,plan,plan_digest):
    """Whether this fix has ended, or moved to a newer base, and nothing can still read this copy."""
    author=plan["author_task"]
    get=lambda sql:queue.db.execute(sql,(author,)).fetchone()
    task=get("SELECT project,status FROM tasks WHERE id=?")
    flow,publication,integration=(get(f"SELECT status,result FROM correction_{table} WHERE author_task=?")
                                  for table in ("continuations","publications","integrations"))
    if (not task or task["project"]!=project.name or not flow
            or flow["status"] in ("inspecting","preparing","inspection_interrupted")
            or queue.db.execute("SELECT 1 FROM tasks WHERE status IN ('ready','running') "
                "AND json_extract(payload,'$.correction.preparation_digest')=?",(plan_digest,)).fetchone()):return False
    # It may wait for days, and a copy is made again from the kept patch.
    if flow["status"]=="waiting_checks":return True
    if (task["status"]=="superseded" or integration and integration["status"]=="integrated"
            or get("SELECT 1 FROM discovered_findings WHERE author_task=? AND status='merged'")):
        # An unsent export or a host claim may still need to settle.
        return ((not publication or publication["status"] in ("blocked","published"))
                and (not integration or integration["status"] in ("blocked","integrated")))
    used=[json.loads(row["result"] or "{}") for row in (flow,publication) if row]
    if plan_digest in (used[0].get("preparation_digest"),
            used[-1].get("bundle",{}).get("plan",{}).get("correction",{}).get("preparation_digest")):return False
    return plan["base"]!=_base(project)


def remove_old_copies(queue,config):
    """Delete the full history copies that ended or moved fixes left behind. Controller lock required.

    A copy is renamed first, so one that a crash left half deleted is recognized and finished.
    """
    from .autonomy import record
    folder=queue.state.resolve()/"corrections"
    if queue.control("paused")=="1" or not folder.is_dir() or folder.is_symlink():return
    # Half-deleted ones first, so a newer copy with the same name can follow.
    for path in sorted(folder.iterdir(),key=lambda path:path.suffix!=".removing"):
        plan_digest,_,suffix=path.name.partition(".")
        if not re.fullmatch(r"[a-f0-9]{64}",plan_digest) or suffix not in ("","removing"):continue
        name="KikiOps";doomed=folder/(plan_digest+".removing")
        if not suffix:
            try:
                _directory(path);intent=_read(path/"intent.json");plan=intent["plan"]
                project=config.projects.get(plan["project"])
                if (not project or intent!={"schema":1,"plan":plan,"plan_digest":plan_digest}
                        or proposal.digest(canonical(plan))!=plan_digest
                        or not _copy_unneeded(queue,project,plan,plan_digest)):continue
            except GitCleanupUnconfirmed:
                queue.pause("Correction copy inspection cleanup requires verification",recovery=True)
                return
            except (ValueError,KeyError,TypeError,OSError):continue
            name=project.name
        try:
            with _lock(folder/(plan_digest+".lock")):
                if not suffix:
                    # Newer Git versions also leave the staged pack's reverse index here.
                    if {entry.name for entry in path.iterdir()}-{"base.rev"}!={"intent.json","receipt.json","objects.git"}:
                        raise ValueError("Unexpected correction copy contents")
                    _store_shape(path/"objects.git",plan)
                    os.rename(path,doomed);_fsync(folder)
                _directory(doomed)
                shutil.rmtree(doomed);_forget_verified(queue,plan_digest)
        except PreparationBusy:continue  # Next time.
        except (ValueError,OSError):
            # Say so once. The copy stays, and only its disk space is lost.
            if not queue.control("cleanup:"+plan_digest):
                queue.control("cleanup:"+plan_digest,"kept")
                record(queue,name,f"An old working copy could not be deleted and still uses disk space: corrections/{plan_digest[:12]}")


def _assertion_failure(output,marker):
    """Recognize a terminal Python assertion or one Flutter machine matcher failure.

    Test print events cannot become machine error events. Truncated, malformed,
    incidental output and fixture/runtime exceptions fail closed.
    """
    if not isinstance(output,str):return False
    lines=output.splitlines()
    header="Traceback (most recent call last):"
    if re.fullmatch(r"AssertionError(?:: .+)?",marker) and lines.count(header)==1:
        # The exception record is the first unindented line after the stack.
        # A runtime exception's multiline message may end with AssertionError.
        stack=lines[lines.index(header)+1:]
        record=next((index for index,line in enumerate(stack) if line and not line[0].isspace()),None)
        if (record is not None and record>0 and stack[record]==marker
                and record==len(stack)-1 and stack[0].startswith('  File "')):return True
    try:events=[json.loads(line) for line in lines if line.strip()]
    except ValueError:return False
    if not events or any(not isinstance(event,dict) for event in events):return False
    errors=[event for event in events if event.get("type")=="error"]
    starts=[event for event in events if event.get("type")=="start"]
    done=[event for event in events if event.get("type")=="done"]
    if (not errors or len(starts)!=1 or starts[0].get("protocolVersion")!="0.1.1"
            or len(done)!=1 or done[0].get("success") is not False or events[-1]!=done[0]):return False
    # Grouped fixes may prove several bugs at once, but every failure must be an assertion.
    tests=[error.get("testID") for error in errors]
    if (any(type(test) is not int for test in tests) or len(set(tests))!=len(tests)
            or any(error.get("isFailure") is not True or not isinstance(error.get("error"),str) for error in errors)
            or not any(marker in error["error"].splitlines() for error in errors)):return False
    for test in tests:
        started=[e for e in events if e.get("type")=="testStart" and isinstance(e.get("test"),dict) and e["test"].get("id")==test]
        finished=[e for e in events if e.get("type")=="testDone" and e.get("testID")==test]
        if len(started)!=1 or len(finished)!=1 or finished[0].get("result")!="failure":return False
    return not any(e.get("type")=="testDone" and e.get("result") in ("failure","error") and e.get("testID") not in tests for e in events)


def publication_evidence(queue,config,author_task,regression_check,assertion_marker,*,local=None):
    """Verify observed red/green receipts; never execute tests or infer merge authority."""
    from dataclasses import replace
    from . import local_validation as validation
    from .validation_queue import correction_checks,project_plan,compact
    if (not isinstance(regression_check,str) or not isinstance(assertion_marker,str)
            or not 1<=len(assertion_marker.encode())<=200 or '\n' in assertion_marker or '\r' in assertion_marker):
        raise ValueError('Explicit bounded regression check and assertion marker required')
    row=queue.db.execute('SELECT * FROM correction_continuations WHERE author_task=?',(author_task,)).fetchone()
    if not row or row['status']!='validation_finished':
        raise ValueError('Completed explicitly enrolled correction continuation required')
    approved=json.loads(row['approval']);result=json.loads(row['result'])
    project=_current_continuation(queue,config,approved)
    initial_evidence,_=_evidence(queue,config,project,author_task,approved['regression_paths'])
    prepared=inspect_candidates(queue,config,project,author_task,approved['regression_paths'],
        result['preparation_digest'],max_object_mb=approved['max_object_mb'])
    plan=project_plan(config,project)
    defect=json.loads(queue.db.execute('SELECT payload FROM tasks WHERE id=?',(author_task,)).fetchone()['payload'])['defect']
    repairs=repaired_checks(defect);early=correction_checks(plan,defect)
    if regression_check not in {check['name'] for check in plan['checks']}:
        raise ValueError('Unknown approved regression check')
    observed={}
    for variant in ('regression','correction'):
        task=_continuation_job(queue,config,approved,result,variant)
        payload=json.loads(task['payload'])
        report=json.loads(task['result'] or '{}').get('local_validation')
        observed[variant]=compact(report,plan,project,payload['candidate'],payload['base'],evidence_only=False)
    candidate_project=replace(project,path=Path(prepared['path']))
    green=compact((local or validation.run_local)(candidate_project,config.state,plan,
        prepared['correction_candidate'],prepared['base'],evidence_only=True,checks=early),plan,candidate_project,
        prepared['correction_candidate'],prepared['base'],evidence_only=True)
    # With quick checks this proves only those. The merge candidate still needs every check.
    wanted='targeted_passed' if early and not {c['name'] for c in validation.required_checks(plan)}<=set(early) else 'full_passed'
    if (green['status']!=wanted or not green['includes_supplied_base']
            or observed['correction']['status']!=wanted
            or early and any([item['name'] for item in report['checks']]!=early for report in (green,*observed.values()))
            or green['environment_digest']!=observed['correction']['environment_digest']):
        raise ValueError('Passed current correction validation required')
    red=observed['regression']
    failures=[item for item in red['checks'] if item['status']!='passed'];failed={item['name']:item for item in failures}
    if red['environment_digest']!=green['environment_digest']:raise ValueError('Both candidates need the same environment')
    if repairs:
        if regression_check!=repairs[0] or any(name not in failed or failed[name]['status'] not in ('failed','timeout') for name in repairs):
            raise ValueError('Every check under repair must fail on the unchanged base')
    elif len(failures)!=1 or failures[0]['name']!=regression_check or failures[0]['status']!='failed':
        raise ValueError('Exactly the approved regression assertion must fail')
    context={'schema':validation.SCHEMA,'validator_version':validation.__version__,'project':project.name,
             'repository':project.repository,'checkout':str(candidate_project.path.resolve()),
             'candidate':prepared['regression_candidate'],'base':prepared['base'],
             'plan_digest':validation.digest(plan)}
    now=time.time();receipts=[]
    for name in repairs or [regression_check]:
        receipt=validation.read_receipt(config.state/'validation',failed[name]['receipt']);receipts.append(receipt)
        if (not receipt or any(receipt.get(k)!=v for k,v in context.items())
                or receipt.get('check')!=name or receipt.get('status')!=failed[name]['status']
                or not repairs and (type(receipt.get('exit_code')) is not int or receipt['exit_code']!=1
                    or not _assertion_failure(receipt.get('output_tail'),assertion_marker))
                or receipt.get('cleanup_confirmed') is not True
                or type(receipt.get('finished_at')) not in (int,float)
                or not 0<=now-receipt['finished_at']<=plan['cache_hours']*3600
                or receipt['finished_at']!=failed[name].get('finished_at')
                or validation.digest(receipt.get('environment'))!=green['environment_digest']
                or failed[name]['receipt']!=validation.digest(validation.receipt_identity({**context,'environment':receipt.get('environment')},{**receipt,'name':name}))
                or next(item['finished_at'] for item in green['checks'] if item['name']==name)<receipt['finished_at']):
            raise ValueError('Exact current regression assertion and confirmed cleanup required')
    evidence,_=_evidence(queue,config,project,author_task,approved['regression_paths'])
    _current_continuation(queue,config,approved)
    if evidence!=initial_evidence or project_plan(config,project)!=plan:
        raise ValueError('Publication authority changed during regression evidence inspection')
    return {'schema':1,'preparation_digest':result['preparation_digest'],
            'regression_candidate':prepared['regression_candidate'],'correction_candidate':prepared['correction_candidate'],
            'correction_tree':prepared['correction_tree'],'regression_check':regression_check,
            'regression_receipt_digest':validation.digest(receipts if repairs else receipt),'validation_digest':validation.digest(green),
            'author_execution':evidence['author_execution'],'review_execution':evidence['review_execution'],
            'expires_at':int(min(*(r['finished_at'] for r in receipts),*(c['finished_at'] for c in green['checks']))+plan['cache_hours']*3600)}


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
    paths=proposal.check_scope(regression_paths) if regression_paths else []
    if (approved["role"]!=row["role"] or not set(paths)<set(proposal.check_scope(payload["paths"]))
            or bool(paths)==bool(repaired_checks(payload["defect"]))):
        raise ValueError("Separate regression and correction scopes required")
    manifest=json.loads(row["result"] or "{}").get("proposal") or {"head":payload["head"]}
    if _base(project)!=payload["head"] and (len(manifest)==1 or not base_allowed(queue,project,author_task,manifest,_base(project))):
        raise ValueError("Correction base changed")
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
        return _admit_continuation(queue,plan)


def _admit_continuation(queue,plan):
    # The caller holds the transaction in which this exact plan was rechecked.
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
        if status in ("inspecting","preparing"):queue.control("step_boot",boot_id())
        queue.db.execute("UPDATE correction_continuations SET status=?,result=?,updated=? WHERE author_task=?",
                         (status,canonical(result).decode(),time.time(),author_task))
        queue.event("correction_continuation",status,author_task)


def _checks_differ(config,approved):
    """Whether the operator's checks are not the approved ones right now, for example halfway through an edit."""
    from .integration import project_policy
    from .local_validation import digest
    from .validation_queue import project_plan
    try:
        project=config.projects[approved["project"]]
        return (digest(project_plan(config,project))!=approved["validation_plan_digest"]
                or "policy_digest" in approved and digest(project_policy(project))!=approved["policy_digest"])
    except (ValueError,KeyError,TypeError,OSError):return True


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
    from .validation_queue import _correction_context,admitted
    from .local_validation import digest
    _,_,expected=_correction_context(queue,config,approved["project"],approved["author_task"],
        approved["regression_paths"],result["preparation_digest"],variant=variant,max_object_mb=approved["max_object_mb"])
    row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(result[variant+"_task"],)).fetchone()
    actual=json.loads(row["payload"]) if row else {}
    # A retry retains the original queue identity and authority.
    if actual:actual=admitted(actual)
    if (not row or row["project"]!=approved["project"] or row["role"]!="reviewer"
            or row["dedupe"]!="local-validation:"+digest(expected) or actual!=expected):
        raise ValueError("Existing correction validation task differs from approved continuation")
    return row


def checks_running(queue,author_task):
    """Whether a check this fix is judged by is queued or running, for example because someone retried it."""
    for table in ("continuations","integrations"):
        row=queue.db.execute(f"SELECT result FROM correction_{table} WHERE author_task=?",(author_task,)).fetchone()
        result=json.loads(row["result"] or "{}") if row else {}
        if any(queue.db.execute("SELECT 1 FROM tasks WHERE id=? AND status IN ('ready','running')",(result.get(name),)).fetchone()
               for name in ("regression_task","correction_task","validation_task","base_task")):return True
    return False


def recover_continuations(queue,config):
    """Reconcile interrupted inspection/preparation before ANY dispatch."""
    boot=queue.control("step_boot") or ""
    for row in queue.db.execute("SELECT * FROM correction_publications WHERE status='inspecting'").fetchall():
        queue.pause("Interrupted publication inspection; verify process cleanup before resuming",recovery=True,boot=boot)
        _publication_state(queue,row["author_task"],"inspection_interrupted",json.loads(row["result"]))
    for row in queue.db.execute("SELECT * FROM correction_integrations WHERE status='inspecting'").fetchall():
        queue.pause("Interrupted integration inspection; verify process cleanup before resuming",recovery=True,boot=boot)
        _integration_state(queue,row["author_task"],"inspection_interrupted",json.loads(row["result"]))
    rows=queue.db.execute("SELECT * FROM correction_continuations WHERE status IN ('inspecting','preparing')").fetchall()
    for row in rows:
        result=json.loads(row["result"] or "{}")
        if row["status"]=="inspecting":
            queue.pause("Interrupted correction inspection; verify process cleanup before resuming",recovery=True,boot=boot)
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
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,subprocess.SubprocessError) as error:
            if boot and boot_id() not in ("",boot) and not isinstance(error,GitCleanupUnconfirmed):
                # The machine restarted, so nothing still writes this copy. Set it aside for deletion and prepare it again.
                copy=queue.state.resolve()/"corrections"/result["preparation_digest"];doomed=copy.with_name(copy.name+".removing")
                if copy.is_dir() and not copy.is_symlink() and not doomed.exists():os.rename(copy,doomed)
                _continuation_state(queue,row["author_task"],"enrolled",{})
                continue
            queue.pause("Interrupted correction preparation; verify process cleanup and private evidence",recovery=True,boot=boot)
            _continuation_state(queue,row["author_task"],"blocked",{**result,"publication_authorized":False,
                "summary":"Interrupted preparation requires inspection; no automatic retry"})
        else:_continuation_state(queue,row["author_task"],"prepared",result)


def _reason(error):
    """This controller's own refusals say what was wrong. Any other error may quote private content."""
    from .autonomy import line
    if type(error) in (ValueError,GitCleanupUnconfirmed,PreparationBusy,StorageUnavailable) and str(error):return line(error,300)
    return "Correction continuation requires private inspection; no automatic retry"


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
                "summary":_reason(error),**({"checks_differed":True} if _checks_differ(config,approved) else {})})
        if queue.control("paused")=="1":return


def publication_plan(queue,config,author_task,*,regression_check,assertion_marker):
    """Explicitly enroll one defect; notebook prose never grants publication authority."""
    from .integration import tree_entries,workflow_digest
    from .privacy import require_clear
    from .validation_queue import project_plan
    integer(author_task,1,2**63-1,"author_task")
    row=queue.db.execute("SELECT approval FROM correction_continuations WHERE author_task=?",(author_task,)).fetchone()
    if not row:raise ValueError("Explicit correction continuation required before publication enrollment")
    approved=json.loads(row["approval"])
    project=_current_continuation(queue,config,approved)
    plan=project_plan(config,project)
    if (not isinstance(regression_check,str) or regression_check not in {item["name"] for item in plan["checks"]}
            or not isinstance(assertion_marker,str) or not 1<=len(assertion_marker.encode())<=200
            or any(ord(c)<32 or ord(c)==127 for c in assertion_marker)):
        raise ValueError("Approved regression check and bounded exact assertion marker required")
    require_clear(assertion_marker.encode())
    value={"schema":1,"controller_id":queue.control("controller_id"),"project":project.name,
           "author_task":author_task,"continuation_digest":proposal.digest(canonical(approved)),
           "regression_check":regression_check,"assertion_marker":assertion_marker,"base":_base(project),
           "workflow_tree_digest":workflow_digest(tree_entries(project,_base(project)))}
    # The host files each publication under its approval, so a fix that started over needs a new one.
    again=queue.db.execute("SELECT moved FROM moved_fixes WHERE author_task=?",(author_task,)).fetchone()
    if again:value["started_over"]=again["moved"]
    return {"plan":value,"plan_digest":proposal.digest(canonical(value))}


def _current_publication(queue,config,approved):
    if not isinstance(approved,dict):raise ValueError("Explicit publication enrollment required")
    current=publication_plan(queue,config,approved["author_task"],regression_check=approved["regression_check"],
                             assertion_marker=approved["assertion_marker"])
    # Enrolled by an older version.
    if "started_over" not in approved:current["plan"].pop("started_over",None)
    if current["plan"]!=approved:raise ValueError("Publication enrollment changed")
    return current


def enroll_publication(queue,config,plan,approved_digest):
    if not isinstance(plan,dict) or proposal.digest(canonical(plan))!=approved_digest:
        raise ValueError("Exact publication enrollment digest required")
    _current_publication(queue,config,plan)
    with queue.transaction():
        row=queue.db.execute("SELECT approval FROM correction_publications WHERE author_task=?",(plan["author_task"],)).fetchone()
        if row:
            if json.loads(row["approval"])!=plan:raise ValueError("Publication enrollment cannot be replaced")
            return False
        queue.db.execute("INSERT INTO correction_publications VALUES(?,?,'enrolled',NULL,?)",
                         (plan["author_task"],canonical(plan).decode(),time.time()))
        queue.event("publication_enrolled","Exact correction publication continuation approved",plan["author_task"])
    return True


def _publication_state(queue,author_task,status,result):
    with queue.transaction():
        if status=="inspecting":queue.control("step_boot",boot_id())
        queue.db.execute("UPDATE correction_publications SET status=?,result=?,updated=? WHERE author_task=?",
                         (status,canonical(result).decode(),time.time(),author_task))
        queue.event("correction_publication",status,author_task)


def _publication_bundle(queue,config,approved,created_at,local,*,wording=None):
    from .publisher import prepare_correction_bundle,verify_bundle
    _current_publication(queue,config,approved)
    bundle=prepare_correction_bundle(queue,config,approved["author_task"],created_at,
        regression_check=approved["regression_check"],assertion_marker=approved["assertion_marker"],local=local,wording=wording)
    verify_bundle(bundle,bundle["plan_sha256"])
    _current_publication(queue,config,approved)
    if bundle["plan"]["workflow_tree_digest"]!=approved["workflow_tree_digest"]:
        raise ValueError("Exact enrolled workflows changed")
    return bundle


def advance_publications(queue,config,*,local=None):
    """Controller-only private outbox preparation, without model, tests or GitHub calls."""
    from .publisher import save_bundle
    recover_continuations(queue,config)
    if queue.control("paused")=="1" or not config.local_validation_queue_enabled:return
    rows=queue.db.execute("SELECT * FROM correction_publications WHERE status='enrolled' ORDER BY updated,author_task LIMIT 16").fetchall()
    for row in rows:
        author_task=row["author_task"];approved=json.loads(row["approval"])
        queue.db.execute("UPDATE correction_publications SET updated=? WHERE author_task=?",(time.time(),author_task))
        continuation=queue.db.execute("SELECT status FROM correction_continuations WHERE author_task=?",(author_task,)).fetchone()
        if continuation and continuation["status"] in ("enrolled","prepared","validating") or checks_running(queue,author_task):continue
        result={"created_at":int(time.time())}
        _publication_state(queue,author_task,"inspecting",{**result,"resume_status":"enrolled"})
        try:
            result["bundle"]=_publication_bundle(queue,config,approved,result["created_at"],local)
            save_bundle(config.state,result["bundle"])
            _publication_state(queue,author_task,"ready",result)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,subprocess.SubprocessError) as error:
            if isinstance(error,GitCleanupUnconfirmed):
                queue.pause("Publication inspection cleanup requires verification",recovery=True)
            _publication_state(queue,author_task,"blocked",{"summary":"Publication evidence requires private inspection; no automatic retry"})
        if queue.control("paused")=="1":return


def publication_export(queue,config,author_task,*,local=None):
    """Recheck the durable outbox under the controller lock before host publication."""
    if queue.control("paused")=="1":raise ValueError("Paused controller cannot authorize publication")
    row=queue.db.execute("SELECT * FROM correction_publications WHERE author_task=?",(author_task,)).fetchone()
    if not row or row["status"]!="ready":raise ValueError("Current publication outbox entry required")
    if checks_running(queue,author_task):raise ValueError("Checks of this correction are running again")
    approved=json.loads(row["approval"]);result=json.loads(row["result"])
    _publication_state(queue,author_task,"inspecting",{**result,"resume_status":"ready"})
    from .publisher import WORDING
    # The host asks once for the export and again before every write. The first of these reads the whole copy again.
    now=time.time()
    if not 0<=now-result.get("fully_checked",0)<FULL_CHECK_SECONDS:
        _forget_verified(queue,result["bundle"]["plan"]["correction"]["preparation_digest"]);result["fully_checked"]=now
    try:
        # The wording was fixed when the outbox was prepared, possibly by an older version.
        wording={k:result["bundle"]["plan"][k] for k in WORDING if k in result["bundle"]["plan"]}
        fresh=_publication_bundle(queue,config,approved,result["created_at"],local,wording=wording)
        if fresh!=result["bundle"]:raise ValueError("Publication evidence changed since outbox preparation")
    except (ValueError,KeyError,TypeError,OSError,RuntimeError,subprocess.SubprocessError) as error:
        if isinstance(error,GitCleanupUnconfirmed):queue.pause("Publication inspection cleanup requires verification",recovery=True)
        # The host asks for this only before it requests a PR, so an expired export was never sent.
        late={"unsent":True} if result["bundle"]["plan"]["expires_at"]<=time.time() else {}
        _publication_state(queue,author_task,"blocked",{"summary":"Publication authorization no longer current",**late})
        raise
    _publication_state(queue,author_task,"ready",result)
    return {"schema":1,"controller_id":queue.control("controller_id"),"project":approved["project"],
            "author_task":author_task,"approval_digest":proposal.digest(canonical(approved)),"bundle":fresh}


def ack_publication(queue,author_task,approval_digest,receipt):
    """Record an already-observed host outcome; blocked entries remain blocked.

    This writes SQLite only. Published entries cannot export authorization for
    another send. It neither creates a PR nor queues any model/integration work.
    """
    fields={"state","plan_sha256","number","head","base"}
    if (not isinstance(receipt,dict) or set(receipt)!=fields or receipt["state"]!="draft_created"
            or type(receipt["number"]) is not int or receipt["number"]<1
            or any(not isinstance(receipt[key],str) or not SHA.fullmatch(receipt[key]) for key in ("head","base"))):
        raise ValueError("Exact verified host publication receipt required")
    with queue.transaction():
        row=queue.db.execute("SELECT * FROM correction_publications WHERE author_task=?",(author_task,)).fetchone()
        if not row or row["status"] not in ("ready","published"):
            raise ValueError("Blocked or incomplete publication requires private inspection")
        approved=json.loads(row["approval"]);result=json.loads(row["result"] or "{}")
        bundle=result.get("bundle",{});plan=bundle.get("plan",{})
        if (proposal.digest(canonical(approved))!=approval_digest or not bundle
                or receipt["plan_sha256"]!=bundle["plan_sha256"] or receipt["base"]!=plan["base_sha"]):
            raise ValueError("Host receipt differs from enrolled publication")
        if row["status"]=="published":
            if result.get("receipt")!=receipt:raise ValueError("Published outcome cannot be replaced")
            return receipt
        result["receipt"]=receipt
        queue.db.execute("UPDATE correction_publications SET status='published',result=?,updated=? WHERE author_task=?",
                         (canonical(result).decode(),time.time(),author_task))
        queue.event("correction_publication","Host publication outcome recorded; integration still required",author_task)
    return receipt


def block_unsent(queue,project,author_task,approval_digest):
    """The host proved no PR request was ever attempted, so this approval can end."""
    row=queue.db.execute("SELECT * FROM correction_publications WHERE author_task=?",(author_task,)).fetchone()
    if not row or json.loads(row["approval"])["project"]!=project.name or proposal.digest(canonical(json.loads(row["approval"])))!=approval_digest:
        raise ValueError("Exact enrolled publication required")
    if row["status"]=="blocked":return
    if row["status"]!="ready":raise ValueError("Only an unpublished outbox entry can end unsent")
    _publication_state(queue,author_task,"blocked",{"summary":"It could not be sent to GitHub in time","unsent":True})


def block_taken(queue,project,author_task,approval_digest,number):
    """The host found this PR in a person's hands, so KikiOps stops here and leaves it alone."""
    integer(number,1,2**63-1,"pr")
    row=queue.db.execute("SELECT * FROM correction_publications WHERE author_task=?",(author_task,)).fetchone()
    if (not row or json.loads(row["approval"])["project"]!=project.name or proposal.digest(canonical(json.loads(row["approval"])))!=approval_digest
            or row["status"] not in ("ready","blocked")):
        raise ValueError("Exact unsettled publication required")
    if row["status"]=="ready":_publication_state(queue,author_task,"blocked",{"summary":"Someone took over its PR","taken":number})


# Two commits cross from the host. Everything else in the published tree already
# exists locally, because it is byte-identical to the validated correction.
MAX_COMMIT_BYTES = 4096
MAX_RENEWALS = 3
MAX_TRANSFER_OBJECTS = 2000
MAX_TRANSFER_BYTES = 16*1024*1024
INTEGRATION_ERRORS = (ValueError,LookupError,TypeError,OSError,RuntimeError,subprocess.SubprocessError)


def _published(queue,author_task):
    row=queue.db.execute("SELECT * FROM correction_publications WHERE author_task=?",(author_task,)).fetchone()
    if not row:raise ValueError("Explicit publication enrollment required before integration enrollment")
    return row


def integration_plan(queue,config,author_task,*,priority="P1"):
    """Bind one published correction to the final integration lane; never merge authority."""
    from .integration import project_policy
    from .local_validation import digest
    from .store import SEVERITY
    from .validation_queue import project_binding,project_plan
    integer(author_task,1,2**63-1,"author_task")
    if priority not in SEVERITY:raise ValueError("Explicit integration priority required")
    row=_published(queue,author_task)
    if row["status"] in ("blocked","inspection_interrupted"):raise ValueError("Publication requires private inspection first")
    publication=json.loads(row["approval"]);_current_publication(queue,config,publication)
    project=config.projects[publication["project"]];policy=project_policy(project);plan=project_plan(config,project)
    if (not config.local_validation_queue_enabled or digest(plan)!=policy["validation_plan_digest"]
            or publication["workflow_tree_digest"]!=policy["workflow_tree_digest"]):
        raise ValueError("Integration policy differs from the approved validation plan or workflows")
    value={"schema":1,"controller_id":queue.control("controller_id"),"project":project.name,
           "project_binding":project_binding(project),"author_task":author_task,
           "publication_digest":proposal.digest(canonical(publication)),"policy_digest":digest(policy),
           "validation_plan_digest":digest(plan),"priority":priority,
           "acquisition":{"commits":2,"max_commit_bytes":MAX_COMMIT_BYTES}}
    return {"plan":value,"plan_digest":proposal.digest(canonical(value)),"merge_authorized":False}


def _current_integration(queue,config,approved):
    current=integration_plan(queue,config,approved["author_task"],priority=approved["priority"])
    if current["plan"]!=approved:raise ValueError("Integration enrollment changed")
    return config.projects[approved["project"]]


def enroll_integration(queue,config,plan,approved_digest):
    """Admit one exact continuation, or explicitly reopen the same blocked one."""
    if not isinstance(plan,dict) or proposal.digest(canonical(plan))!=approved_digest:
        raise ValueError("Exact integration enrollment digest required")
    with queue.transaction():
        _current_integration(queue,config,plan)
        row=queue.db.execute("SELECT * FROM correction_integrations WHERE author_task=?",(plan["author_task"],)).fetchone()
        if row and json.loads(row["approval"])!=plan:
            # A changed policy or plan needs a new approval, but never under live work.
            if row["status"]!="blocked":raise ValueError("Active integration enrollment cannot be replaced")
        elif row and row["status"]!="blocked":return False
        queue.db.execute("INSERT OR REPLACE INTO correction_integrations VALUES(?,?,'enrolled',NULL,?)",
                         (plan["author_task"],canonical(plan).decode(),time.time()))
        queue.event("integration_enrolled","Exact published correction approved for the integration lane",plan["author_task"])
    return True


def _integration_state(queue,author_task,status,result):
    with queue.transaction():
        if status=="inspecting":queue.control("step_boot",boot_id())
        queue.db.execute("UPDATE correction_integrations SET status=?,result=?,updated=? WHERE author_task=?",
                         (status,canonical(result).decode(),time.time(),author_task))
        queue.event("correction_integration",status,author_task)


def _block_integration(queue,config,row,result,summary,error=None):
    """Stop this work and free its lane, unless a host claim still owns the outcome."""
    from . import merge_train
    if isinstance(error,GitCleanupUnconfirmed):
        queue.pause("Integration inspection cleanup requires verification",recovery=True)
    if error is not None and _checks_differ(config,json.loads(row["approval"])):result={**result,"checks_differed":True}
    project=config.projects.get(json.loads(row["approval"])["project"])
    if "ticket" not in result and result.get("ticketing") and project:
        # Interrupted between admission and recording: find this exact PR head's own ticket.
        # A different priority means admission was refused and the ticket belongs to someone else.
        receipt=json.loads(_published(queue,row["author_task"])["result"])["receipt"];priority=json.loads(row["approval"])["priority"]
        for entry in merge_train.list_train(queue,project)["entries"]:
            if (entry["pr"],entry["head"],entry["severity"])==(receipt["number"],receipt["head"],priority):result={**result,"ticket":entry["id"]}
    if "ticket" in result:
        try:
            if not project:raise ValueError("Project no longer allowlisted")
            ticket=merge_train.ticket(queue,project,result["ticket"])
            if ticket["status"] in ("queued","reserved"):
                merge_train.release(queue,project,ticket["id"],ticket["revision"],"failed")
        except ValueError:
            # The lane may stay held, but blocked work must never still be offered to the host.
            queue.db.execute("UPDATE merge_operations SET status='retired' WHERE ticket_id=? AND status='ready'",(result["ticket"],))
            # An unresolved host claim owns the lane until it is acknowledged.
            if queue.db.execute("SELECT 1 FROM merge_operations WHERE ticket_id=? AND status='claimed'",(result["ticket"],)).fetchone():
                if queue.db.execute("SELECT status FROM correction_integrations WHERE author_task=?",(row["author_task"],)).fetchone()["status"]!=row["status"]:
                    _integration_state(queue,row["author_task"],row["status"],result)
                return {"author_task":row["author_task"],"status":row["status"]}
            summary+="; its lane reservation could not be released, inspect the merge train"
    _integration_state(queue,row["author_task"],"blocked",{**result,"summary":summary,"merge_authorized":False})
    return {"author_task":row["author_task"],"status":"blocked","summary":summary}


def integration_request(queue,project):
    """The exact published PR for which this controller needs a host observation."""
    for row in queue.db.execute("SELECT * FROM correction_integrations WHERE status IN ('enrolled','waiting_lane') "
                                "ORDER BY updated,author_task").fetchall():
        approved=json.loads(row["approval"]);publication=_published(queue,row["author_task"])
        if approved["project"]!=project.name or publication["status"]!="published":continue
        receipt=json.loads(publication["result"])["receipt"]
        # Rotate on selection, so one PR the host cannot read never starves the others.
        queue.db.execute("UPDATE correction_integrations SET updated=? WHERE author_task=?",(time.time(),row["author_task"]))
        return {"schema":1,"controller_id":approved["controller_id"],"project":project.name,
                "author_task":row["author_task"],"approval_digest":proposal.digest(canonical(approved)),
                "pr":receipt["number"],"head":receipt["head"],"base":receipt["base"]}
    return None


def _acquire(queue,project,correction,commits,*,head,base,candidate):
    """Add verified objects to the source database; refs, index and files stay untouched."""
    tree=correction["correction_tree"]
    if not isinstance(commits,list) or len(commits)!=2:raise ValueError("Exact head and candidate commits required")
    parents={head:[base],candidate:[base,head]}
    if len(parents)!=2:raise ValueError("Distinct head and candidate required")
    raw={}
    for oid,encoded in zip((head,candidate),commits):
        if not isinstance(encoded,str) or len(encoded)>MAX_COMMIT_BYTES*4//3+4:raise ValueError("Commit exceeds the approved bound")
        data=base64.b64decode(encoded,validate=True)
        expected="".join(["tree ",tree,"\n",*("parent "+p+"\n" for p in parents[oid]),"author "]).encode()
        if (len(data)>MAX_COMMIT_BYTES or not data.startswith(expected)
                or hashlib.sha1(b"commit "+str(len(data)).encode()+b"\0"+data).hexdigest()!=oid):
            raise ValueError("Published commit differs from the validated correction")
        raw[oid]=data
    store=queue.state.resolve()/"corrections"/correction["preparation_digest"]/"objects.git";_directory(store)
    # Reading the proof store never changes it; every copied object is checked by hash.
    listed=_git(store,"rev-list","--objects","--no-object-names",correction["correction_candidate"],"--not",base,"--",
                limit=MAX_TRANSFER_OBJECTS*41).split()
    rows=[line.decode("ascii").split() for line in _git(store,"cat-file","--batch-check=%(objectname) %(objecttype) %(objectsize)",
          data=b"".join(oid+b"\n" for oid in listed)).splitlines()]
    if len(rows)!=len(listed) or any(len(r)!=3 or not r[2].isdigit() for r in rows) or sum(int(r[2]) for r in rows)>MAX_TRANSFER_BYTES:
        raise ValueError("Validated correction objects exceed the acquisition bound")
    storage_preflight(project.path,required_bytes=sum(int(r[2]) for r in rows)+2*MAX_COMMIT_BYTES,allocation_units=len(rows)+2)
    def write(kind,oid,data):
        if _git(project.path,"hash-object","-w","-t",kind,"--stdin",data=data,limit=64).decode().strip()!=oid:
            raise ValueError("Acquired object identity differs")
    # Children first, commits last: an interrupted copy leaves only harmless unreferenced objects.
    for kind in ("blob","tree"):
        for oid,_,size in reversed([r for r in rows if r[1]==kind]):
            write(kind,oid,_git(store,"cat-file",kind,oid,limit=int(size)))
    for oid,data in raw.items():write("commit",oid,data)


def accept_candidate(queue,config,project,request):
    """Turn one fresh host observation into acquired objects, a reservation and queued validation.

    The host reports facts only. It cannot choose the PR, head, base or tree.
    """
    from . import integration,merge_train
    from .validation_queue import correction_checks,enqueue_validation,project_plan
    observed=request.get("observation") if isinstance(request,dict) else None
    if (not isinstance(request,dict) or set(request)!={"author_task","approval_digest","observation","commits"}
            or not isinstance(observed,dict) or set(observed)!={"state","head","base","candidate"}
            or observed["state"] not in ("OPEN","MERGED","CLOSED","CHANGED")
            or any(not isinstance(observed[k],str) or not SHA.fullmatch(observed[k]) for k in ("head","base"))):
        raise ValueError("Exact bounded host observation required")
    integer(request["author_task"],1,2**63-1,"author_task")
    if queue.control("paused")=="1":raise ValueError("Paused controller cannot accept an integration candidate")
    recover_continuations(queue,config)
    if queue.control("paused")=="1":raise ValueError("Interrupted inspection requires recovery first")
    row=queue.db.execute("SELECT * FROM correction_integrations WHERE author_task=?",(request["author_task"],)).fetchone()
    if not row:raise ValueError("Explicit integration enrollment required")
    approved=json.loads(row["approval"]);publication=_published(queue,row["author_task"])
    if approved["project"]!=project.name or proposal.digest(canonical(approved))!=request["approval_digest"]:
        raise ValueError("Host observation belongs to another enrollment")
    if row["status"] not in ("enrolled","waiting_lane"):
        # A lost host response: report the durable state without repeating anything.
        return {"author_task":row["author_task"],"status":row["status"]}
    if publication["status"]!="published":raise ValueError("Verified publication receipt required")
    outbox=json.loads(publication["result"]);receipt=outbox["receipt"];result=json.loads(row["result"] or "{}")
    if observed["state"]!="OPEN" or any(observed[k]!=receipt[k] for k in ("head","base")):
        same=observed["state"]=="OPEN" and observed["head"]==receipt["head"]
        why={"moved":True} if same else {"taken":receipt["number"]}
        return _block_integration(queue,config,row,{**result,**why},"Published PR or its base changed; a new correction is required")
    _integration_state(queue,row["author_task"],"inspecting",{**result,"resume_status":row["status"]})
    try:
        if _current_integration(queue,config,approved)!=project:raise ValueError("Allowlisted project changed")
        head,base,candidate,number=receipt["head"],receipt["base"],observed["candidate"],receipt["number"]
        if not isinstance(candidate,str) or not SHA.fullmatch(candidate):raise ValueError("Exact merge candidate required")
        _acquire(queue,project,outbox["bundle"]["plan"]["correction"],request["commits"],head=head,base=base,candidate=candidate)
        integration.initialize(queue)
        def observer(_,wanted):
            if wanted!=number:raise ValueError("Another ticket needs its own observation")
            return {"state":"OPEN","head":head,"base":base}
        _integration_state(queue,row["author_task"],"inspecting",{**result,"ticketing":True,"resume_status":row["status"]})
        result={**result,"ticketing":True}
        # Red and green validation of this exact tree is the approved focused preflight.
        ticket=merge_train.enqueue(queue,project,number,head,approved["priority"],preflight_acknowledged=True,observer=observer)["ticket"]
        result={"ticket":ticket["id"],"merge_authorized":False}
        _integration_state(queue,row["author_task"],"inspecting",{**result,"resume_status":row["status"]})
        first=next(iter(merge_train.list_train(queue,project)["entries"]),None)
        if first is None:raise ValueError("Integration ticket was released during admission")
        if first["id"]!=ticket["id"]:
            _integration_state(queue,row["author_task"],"waiting_lane",result)
            return {"author_task":row["author_task"],"status":"waiting_lane"}
        if first["status"]=="queued":first=merge_train.reserve(queue,project,observer=observer)["ticket"]
        if first["status"]!="reserved" or any(first[k]!=v for k,v in (("id",ticket["id"]),("pr",number),("head",head),("base",base))):
            raise ValueError("Reservation does not belong to this exact candidate")
        defect=json.loads(queue.db.execute("SELECT payload FROM tasks WHERE id=?",(row["author_task"],)).fetchone()["payload"])["defect"]
        task,_=enqueue_validation(queue,config,project.name,candidate,base,approved["validation_plan_digest"],priority=approved["priority"],
                                  checks=correction_checks(project_plan(config,project),defect,full=True))
        _integration_state(queue,row["author_task"],"validating",
                           {**result,"revision":first["revision"],"candidate":candidate,"validation_task":task})
        return {"author_task":row["author_task"],"status":"validating"}
    except INTEGRATION_ERRORS as error:
        return _block_integration(queue,config,row,result,"Integration candidate requires private inspection; no automatic retry",error)


def _renew_evidence(queue,config,project,author_task,status,result,task):
    """Run the full checks again if they, or the final review, grew too old while this waited. True if the caller must wait.

    Waiting for a usage limit is nobody's failed attempt. The PR, the fix and its first review stay.
    """
    from .autonomy import provider_of,record
    from .integration import merge_recommended,project_policy
    from .local_validation import read_receipt
    from .validation_queue import project_plan
    if status!="reviewing" or task["status"] not in ("ready","complete") or result.get("renewed",0)>=MAX_RENEWALS:return False
    keep=project_plan(config,project)["cache_hours"]*3600;now=time.time()
    # A review that starts now still has to end in time.
    margin=min(config.timeout,keep//4) if task["status"]=="ready" else 0
    report=json.loads(queue.db.execute("SELECT result FROM tasks WHERE id=?",(result["validation_task"],)).fetchone()["result"])["local_validation"]
    aged=any(((read_receipt(config.state/"validation",check["receipt"]) or {}).get("finished_at") or 0)+keep<=now+margin for check in report["checks"])
    if task["status"]=="complete":
        # A reviewer who refused has answered. Only an approval may grow too old and be asked for again.
        if not merge_recommended(json.loads(task["result"])):return False
        ended=queue.db.execute("SELECT max(finished) FROM executions WHERE task_id=?",(task["id"],)).fetchone()[0] or 0
        aged=aged or ended+project_policy(project)["review_hours"]*3600<=now
    if not aged:return False
    # Fresh results would only grow old again while no review can run.
    if provider_of(queue,config,dict(task)) is None or queue.usage_count()>=config.daily_max_jobs:return True
    renewed={**{k:v for k,v in result.items() if k!="review_task"},"renewed":result.get("renewed",0)+1}
    with queue.transaction():
        queue.db.execute("UPDATE tasks SET status='superseded',updated=? WHERE id=? AND status='ready'",(now,task["id"]))
        queue.recheck_locked([result["validation_task"]])
        queue.db.execute("UPDATE correction_integrations SET status='validating',result=?,updated=? WHERE author_task=?",(canonical(renewed).decode(),now,author_task))
        record(queue,project.name,"A finished fix waited so long that its test results became too old. They run again, and this does not count as a failed attempt.",author_task=author_task)
    return True


def advance_integrations(queue,config):
    """Controller-only: validated candidate, separate review, then one immutable export."""
    from . import integration
    recover_continuations(queue,config)
    if queue.control("paused")=="1" or not config.local_validation_queue_enabled:return
    rows=queue.db.execute("SELECT * FROM correction_integrations WHERE status IN "
        "('validating','reviewing','exported') ORDER BY updated,author_task LIMIT 16").fetchall()
    for row in rows:
        author_task=row["author_task"];status=row["status"];result=json.loads(row["result"]);approved=json.loads(row["approval"])
        queue.db.execute("UPDATE correction_integrations SET updated=? WHERE author_task=?",(time.time(),author_task))
        try:
            author=queue.db.execute("SELECT status FROM tasks WHERE id=?",(author_task,)).fetchone()
            if status=="reviewing":
                # An export that committed just before an interruption is already durable; adopt it.
                prepared=queue.db.execute("SELECT id FROM merge_operations WHERE ticket_id=? AND revision=?",
                                          (result["ticket"],result["revision"])).fetchone()
                if prepared:
                    status="exported";result={**result,"operation":prepared["id"]}
                    _integration_state(queue,author_task,status,result);row={**dict(row),"status":status}
            if status=="exported":
                operation=integration.operation(queue,config.projects[approved["project"]],result["operation"])
                if operation["status"]=="acknowledged":
                    if json.loads(operation["outcome"])["status"]=="merged":_integration_state(queue,author_task,"integrated",result)
                    else:
                        reason=json.loads(operation["outcome"])["reason"]
                        number=json.loads(operation["envelope"])["evidence"]["pr"]
                        # None of these is a verdict on the fix itself.
                        result={**result,**({"merged_differently":True} if reason=="merged_differently" else
                            {"taken":number} if reason in ("closed_unmerged","taken_over") else {"unsent":True})}
                        _block_integration(queue,config,row,result,"Host integration was refused, cancelled before sending or merged differently")
                elif operation["status"]=="retired":
                    _block_integration(queue,config,row,{**result,"unsent":True},"Host cancelled the unsent integration before claiming it")
                elif operation["status"]=="ready" and (author["status"]!="waiting_owner"
                        or time.time()>=json.loads(operation["envelope"])["evidence"]["expires_at"]):
                    _block_integration(queue,config,row,{**result,"unsent":True},"Unsent integration was withdrawn or its evidence expired")
                continue
            if author["status"]!="waiting_owner":raise ValueError("Author proposal withdrawn or stale")
            while status in ("validating","reviewing"):
                key="validation_task" if status=="validating" else "review_task"
                task=queue.db.execute("SELECT * FROM tasks WHERE id=?",(result[key],)).fetchone()
                if _renew_evidence(queue,config,config.projects[approved["project"]],author_task,status,result,task):break
                # An interrupted run needs its explicit operator retry, then continues here.
                if task["status"] in ("ready","running","interrupted"):break
                if task["status"]!="complete":raise ValueError("Candidate validation or review did not pass")
                _integration_state(queue,author_task,"inspecting",{**result,"resume_status":status})
                project=_current_integration(queue,config,approved)
                published=json.loads(_published(queue,author_task)["result"]);receipt=published["receipt"]
                if status=="validating":
                    review,_=integration.enqueue_review(queue,config,project,author_task,pr=receipt["number"],head=receipt["head"],
                        base=receipt["base"],candidate=result["candidate"],priority=approved["priority"])
                    payload=json.loads(queue.db.execute("SELECT payload FROM tasks WHERE id=?",(review,)).fetchone()["payload"])
                    if payload["author_execution"]!=published["bundle"]["plan"]["correction"]["author_execution"]:
                        raise ValueError("Published author execution changed")
                    status="reviewing";result={**result,"review_task":review}
                else:
                    envelope=integration.prepare_operation(queue,config,project,result["ticket"],result["revision"],result["review_task"])
                    status="exported";result={**result,"operation":envelope["operation_id"]}
                _integration_state(queue,author_task,status,result)
        except INTEGRATION_ERRORS as error:
            _block_integration(queue,config,row,result,"Integration did not pass its gates; inspect privately, no automatic retry",error)
        if queue.control("paused")=="1":return
