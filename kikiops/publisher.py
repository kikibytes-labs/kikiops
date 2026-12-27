"""Explicit owner-gated private-repository draft publication, separate from workers."""
from __future__ import annotations
import hashlib
import fcntl
from contextlib import contextmanager
import uuid
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote
from .config import NAME, REPO
from .github import SHA, Unreachable, request_failed
from .proposal import build_patch, check_scope, checked_text, digest, load_verified, read_scoped, MAX_PATCH
from .runner import current_base, git, validate
from .privacy import require_clear

HEX64=re.compile(r"^[0-9a-f]{64}$")
BRANCH=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}$")
MAX_BUNDLE=400_000

PR_BODY={False:"Owner-approved draft only. No test, merge, or release certification. Review actual diff and required CI independently.",
         True:"KikiOps correction. A separate review accepted it, and its new test fails before the fix and passes after it. It stays a draft until the exact merge result is validated and reviewed again."}

def plain(text,limit):
    """Model text as harmless words for GitHub: no mention, link, markup or issue reference survives."""
    from .autonomy import line
    text="".join(c if c.isalnum() or c in " .,;:!?'\"()%+-/’“”–—…" else " " for c in line(text,2000))
    # An address, a shortcode such as :name:, and an issue such as GH-12 need no special character.
    # A colon before the "…" of a cut stays, because the host requires that cleaning again changes nothing.
    return line(re.sub(r"(?i)\bwww\.|\bgh-(?=\d)|:(?=[^\s\d…])"," ",text),limit)

TITLE=72
WORDING=("title","summary","wrong","changed","quick_checks","repairs")
# A part of a sentence is complete before punctuation or one of these words.
CLAUSE=re.compile(r"[,;:.!?](?= |$)| (?=(?:when|while|because|if|after|before|although|unless|until|but)\b)",re.I)
DANGLING=set("a an the and or but of to in on at for with by from as than that which who if when is are was were be been has have had do does did can could will would should must may not no it its one only all any each every this these those such same just very".split())

def phrase(text,limit):
    """Clean text cut where it still reads as a phrase, because a title must never end in the middle of one."""
    text=plain(str(text).replace("…"," "),1000).rstrip(" .…")
    whole=lambda part:part.count('"')%2==0 and part.count("(")==part.count(")")
    # A second look leaves out an opening such as "In some games, ".
    for part in (text,text.partition(", ")[2]):
        part=part[:1].upper()+part[1:] if part is not text else part
        if len(part)<=limit and (part is text or len(part)>=30 and whole(part)):return part
        ends=[m.start() for m in CLAUSE.finditer(part) if 30<=m.start()<=limit and whole(part[:m.start()])]
        if ends:return part[:ends[-1]].rstrip(" ,;:")
    words=text[:limit+1].split(" ")[:-1]
    while words and (words[-1].lower().strip(",;:") in DANGLING or not whole(" ".join(words))):words.pop()
    return " ".join(words).rstrip(" ,;:")

def _wording(queue,row,plan):
    """What the PR says: the findings this change delivers, the author's reviewed summary, and which checks were left for later."""
    from .autonomy import claims
    record=claims(queue,row["id"]) or {"addressed":[]}
    found={n:queue.db.execute("SELECT title FROM discovered_findings WHERE id=?",(n,)).fetchone()["title"] for n in record["addressed"]} or {0:row["title"]}
    title=phrase(record["title"],TITLE) if record.get("title") else ""
    if not title:
        # Fixes written before authors named their pull request.
        title=f"Fix {len(found)} related problems" if len(found)>1 else "Fix: "+(phrase(next(iter(found.values())),TITLE-len("Fix: ")) or "a defect")
    return {"title":title,"wrong":[plain(record.get("problems",{}).get(n) or name,240) or "See the diff." for n,name in found.items()],
            "changed":plain(json.loads(row["result"])["summary"],300) or "See the diff.",
            **({"quick_checks":plan["quick_checks"]} if "quick_checks" in plan else {}),
            **({"repairs":record["repairs"]} if record.get("repairs") else {})}

def _pr_text(plan):
    """The layout, the test line and the state are KikiOps' own words. Only the title and two cleaned texts come from a model."""
    if "title" not in plan:return f"KikiOps scoped proposal #{plan['author_task']}",PR_BODY[plan["format"]==3]
    # Prepared by an older version.
    if "summary" in plan:return f"Fix: {plan['title']}",f"What changed: {plan['summary']}\n\n{PR_BODY[True]}"
    group=len(plan["wrong"])>1;quick=plan.get("quick_checks")
    wrong="**What was wrong:**\n"+"\n".join("- "+text for text in plan["wrong"]) if group else "**What was wrong:** "+plan["wrong"][0]
    tested=("A check with the new tests" if group else "The new test")+" failed without this change and passes with it."
    if "repairs" in plan:tested="Without this change the base branch fails these checks, and with it they pass: "+", ".join(plan["repairs"])+"."
    state=(f"The quick checks passed ({', '.join(quick)}), and a separate review accepted the change. The full checks" if quick else
           "All configured checks passed, and a separate review accepted the change. The same checks")
    return plan["title"],"\n\n".join((wrong,"**What changed:** "+plan["changed"],"**How it was tested:** "+tested,
        f"**State when opened:** {state} on the exact merge result and a final review are still to come. KikiOps merges this only after both."))

def canonical(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()

def private_directory(path):
    path.mkdir(parents=True,mode=0o700,exist_ok=True)
    if path.is_symlink() or not path.is_dir() or stat.S_IMODE(path.stat().st_mode)&0o077:
        raise ValueError("Publication directory must be private (0700) and not a symlink")
    return path

def write_new(path,data):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as f:
        f.write(data);f.flush();os.fsync(f.fileno())

def materialize_replacements(originals,patch):
    """Apply only to disposable copies; ensure patch canonicalizes to just permitted changes."""
    with tempfile.TemporaryDirectory(prefix="kikiops-draft-") as tmp:
        root=Path(tmp)
        for name,content in originals.items():
            p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(content)
        env={"PATH":os.environ.get("PATH","/usr/bin:/bin"),"HOME":tmp,"GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"}
        r=subprocess.run(["git","-C",tmp,"apply","-"],input=patch,env=env,capture_output=True,timeout=15)
        if r.returncode:
            raise ValueError("Patch does not apply to approved originals")
        found={p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() or p.is_symlink()}
        if found!=set(originals):
            raise ValueError("Patch changed unexpected files")
        changes=[]
        for name in sorted(originals):
            p=root/name
            if p.is_symlink() or not p.is_file() or p.stat().st_mode&0o111:
                raise ValueError("Non-regular or executable patch result")
            new=checked_text(p.read_bytes())
            if new!=originals[name]:
                require_clear(new.encode())
                changes.append({"path":name,"original_sha256":digest(originals[name].encode()),"replacement":new})
        reconstructed=build_patch(originals,{"summary":"verified","evidence":[],"changes":changes})
        if not changes or reconstructed!=patch:
            raise ValueError("Patch is not the canonical scoped replacement diff")
        return changes


def prepare_bundle(queue,config,task_id,now=None,*,no_hosted_ci=False):
    return _prepare_bundle(queue,config,task_id,now,no_hosted_ci=no_hosted_ci)

def prepare_correction_bundle(queue,config,task_id,now=None,*,regression_check,assertion_marker,local=None,wording=None):
    from .correction import publication_evidence
    proof=publication_evidence(queue,config,task_id,regression_check,assertion_marker,local=local)
    return _prepare_bundle(queue,config,task_id,now,no_hosted_ci=True,correction=proof,wording=wording)

def _prepare_bundle(queue,config,task_id,now=None,*,no_hosted_ci=False,correction=None,wording=None):
    if type(no_hosted_ci) is not bool:raise ValueError("Explicit publication mode required")
    row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
    if not row or row["status"]!="waiting_owner" or row["role"]=="reviewer" or not row["result"]:
        raise ValueError("Author task has no waiting proposal")
    manifest=json.loads(row["result"]).get("proposal")
    kind=json.loads(row["payload"]).get("kind")
    if correction is None:
        if kind!="proposal" or (manifest and "defect" in manifest):
            raise ValueError("Defect proposals cannot enter the automated draft publication path")
    elif kind!="defect_proposal" or not manifest or "defect" not in manifest:
        raise ValueError("Verified correction evidence cannot relabel a proposal")
    if not manifest or manifest["author_task"]!=task_id:
        raise ValueError("Proposal identity missing")
    project=config.projects.get(row["project"])
    if not project or not project.repository or not REPO.fullmatch(project.repository):
        raise ValueError("Draft target repository not configured")
    from .correction import base_allowed
    base=current_base(project)
    if not base_allowed(queue,project,task_id,manifest,base):
        raise ValueError("Local base changed since proposal")
    key="proposal-review:"+str(task_id)+":"+manifest["digest"]
    reviewer=queue.db.execute("SELECT * FROM tasks WHERE project=? AND dedupe=? AND role='reviewer'",(row["project"],key)).fetchone()
    if not reviewer or reviewer["id"]==task_id or reviewer["status"]!="complete" or not reviewer["result"]:
        raise ValueError("Separate completed local review required")
    payload=json.loads(reviewer["payload"])
    if payload!={"kind":"proposal_review","proposal":manifest,"author_task":task_id}:
        raise ValueError("Reviewer did not receive the exact proposal")
    report=validate(json.loads(reviewer["result"]))
    if (report["status"]!="complete" or report["risk"] not in (("LOW",) if correction is None else ("LOW","MEDIUM"))
            or report["findings"]):
        raise ValueError("Only LOW review recommendations eligible for owner draft approval")
    raw=load_verified(config.state,manifest,row["project"])
    require_clear(raw)
    originals=read_scoped(project,base,sorted(manifest["originals"]),git)
    if {p:digest(t.encode()) for p,t in originals.items()}!=manifest["originals"]:
        raise ValueError("Exact originals changed")
    changes=materialize_replacements(originals,raw)
    plan={"format":1,"repository":project.repository,"base_branch":project.base,"base_sha":base,
          "scope":sorted(manifest["originals"]),"proposal_digest":manifest["digest"],"patch":raw.decode(),
          "author_task":task_id,"review_task":reviewer["id"],"review_digest":digest(canonical(report)),
          "risk":report["risk"],"branch":f"kikiops/proposal-{task_id}-{manifest['digest'][:16]}"+("" if base==manifest["head"] else "-"+base[:12]),
          "files":changes,"expires_at":int(time.time() if now is None else now)+86400}
    if no_hosted_ci:
        from .integration import tree_entries, workflow_digest
        plan.update(format=2, workflow_tree_digest=workflow_digest(tree_entries(project,base)))
    if correction is not None:
        plan.update(format=3,correction=correction,expires_at=min(plan["expires_at"],correction["expires_at"]))
        # The same patch may be published again on the same base, so each publication has its own branch.
        if wording is None:
            from .validation_queue import project_plan
            wording=_wording(queue,row,project_plan(config,project))
        if wording:plan.update(wording,branch=f"{plan['branch']}-{int(time.time() if now is None else now)}")
    return {"plan":plan,"plan_sha256":digest(canonical(plan))}

def save_bundle(state,bundle):
    folder=private_directory(state/"drafts")
    path=folder/(bundle["plan_sha256"]+".json")
    data=canonical(bundle)
    if len(data)>MAX_BUNDLE:
        raise ValueError("Draft bundle too large")
    try:write_new(path,data)
    except FileExistsError:
        if path.is_symlink() or path.read_bytes()!=data:
            raise ValueError("Existing bundle mismatch")
    return path

def verify_bundle(bundle,approved,now=None):
    plan=_verified_bundle_identity(bundle,approved)
    _require_live_approval(plan,now)
    return plan

def _require_live_approval(plan,now=None):
    now=time.time() if now is None else now
    if not now<plan["expires_at"]<=now+86400:
        raise ValueError("Draft approval expired before send; no new mutation")

def _verified_bundle_identity(bundle,approved):
    if not isinstance(bundle,dict) or set(bundle)!={"plan","plan_sha256"}:
        raise ValueError("Invalid draft bundle envelope")
    plan=bundle["plan"]
    fields={"format","repository","base_branch","base_sha","scope","proposal_digest","patch","author_task","review_task","review_digest","risk","branch","files","expires_at"}
    if not isinstance(plan,dict) or type(plan.get("format")) is not int or plan["format"] not in (1,2,3):
        raise ValueError("Invalid draft plan")
    if plan["format"] in (2,3):fields.add("workflow_tree_digest")
    if plan["format"]==3:fields.add("correction")
    # Publications prepared by an older version have no wording of their own and still settle.
    worded=plan["format"]==3 and "title" in plan
    older=worded and "summary" in plan
    if worded:fields|={"title"}|({"summary"} if older else {"wrong","changed"}|({"quick_checks","repairs"}&set(plan)))
    if set(plan)!=fields:
        raise ValueError("Invalid draft plan")
    if worded and not older and (not isinstance(plan["wrong"],list) or not 1<=len(plan["wrong"])<=4):
        raise ValueError("Bounded list of fixed problems required")
    texts=[(plan["title"],120),(plan["summary"],300)] if older else [(plan["title"],TITLE),(plan["changed"],300),*((text,240) for text in plan["wrong"])] if worded else []
    if any(not isinstance(text,str) or not text or text!=plain(text,limit) for text,limit in texts):
        raise ValueError("Plain bounded PR wording required")
    if worded and any(not isinstance(plan[key],list) or not 1<=len(plan[key])<=20
            or any(not isinstance(name,str) or not NAME.fullmatch(name) for name in plan[key]) for key in {"quick_checks","repairs"}&set(plan)):
        raise ValueError("Bounded quick check names required")
    if plan["format"] in (2,3) and (not isinstance(plan["workflow_tree_digest"],str) or not HEX64.fullmatch(plan["workflow_tree_digest"])):
        raise ValueError("Exact reviewed workflow tree required")
    if not isinstance(approved,str) or not HEX64.fullmatch(approved) or approved!=bundle["plan_sha256"] or approved!=digest(canonical(plan)):
        raise ValueError("Explicit exact plan digest approval required")
    if not isinstance(plan["repository"],str) or not REPO.fullmatch(plan["repository"]):
        raise ValueError("Invalid repository")
    if not isinstance(plan["base_branch"],str) or not BRANCH.fullmatch(plan["base_branch"]) or ".." in plan["base_branch"]:
        raise ValueError("Invalid base branch")
    if not isinstance(plan["base_sha"],str) or not SHA.fullmatch(plan["base_sha"]):
        raise ValueError("Invalid base commit")
    for k in ("proposal_digest","review_digest"):
        if not isinstance(plan[k],str) or not HEX64.fullmatch(plan[k]):
            raise ValueError("Invalid evidence digest")
    if any(type(plan[k]) is not int or plan[k]<1 for k in ("author_task","review_task")) or plan["author_task"]==plan["review_task"]:
        raise ValueError("Invalid task independence")
    branch=f"kikiops/proposal-{plan['author_task']}-{plan['proposal_digest'][:16]}"
    branches=(branch,branch+"-"+plan["base_sha"][:12]) if plan["format"]==3 else (branch,)
    name=re.sub(r"-[0-9]{10}\Z","",plan["branch"]) if worded and isinstance(plan["branch"],str) else plan["branch"]
    if (plan["risk"] not in (("LOW","MEDIUM") if plan["format"]==3 else ("LOW",)) or name not in branches
            or worded and name==plan["branch"] or plan["branch"]==plan["base_branch"]):
        raise ValueError("Invalid branch or risk")
    if type(plan["expires_at"]) is not int or plan["expires_at"]<=0:
        raise ValueError("Invalid draft approval expiry")
    if not isinstance(plan["patch"],str) or len(plan["patch"].encode())>MAX_PATCH or digest(plan["patch"].encode())!=plan["proposal_digest"]:
        raise ValueError("Patch digest changed")
    require_clear(plan["patch"].encode())
    if plan["format"]==3:_verify_correction_proof(plan["correction"],plan["expires_at"])
    scope=check_scope(plan["scope"])
    if not isinstance(plan["files"],list) or not plan["files"] or len(plan["files"])>len(scope):
        raise ValueError("Invalid patch replacements")
    seen=set()
    for f in plan["files"]:
        if not isinstance(f,dict) or set(f)!={"path","original_sha256","replacement"} or f["path"] not in scope or f["path"] in seen:
            raise ValueError("Unapproved replacement path")
        seen.add(f["path"])
        if not isinstance(f["original_sha256"],str) or not HEX64.fullmatch(f["original_sha256"]) or not isinstance(f["replacement"],str):
            raise ValueError("Invalid replacement")
        require_clear(checked_text(f["replacement"].encode()).encode())
    return plan


def _verify_correction_proof(proof,expires_at):
    fields={'schema','preparation_digest','regression_candidate','correction_candidate','correction_tree',
            'regression_check','regression_receipt_digest','validation_digest',
            'author_execution','review_execution','expires_at'}
    if (not isinstance(proof,dict) or set(proof)!=fields or type(proof['schema']) is not int or proof['schema']!=1
            or type(proof['expires_at']) is not int or expires_at>proof['expires_at']
            or not isinstance(proof['regression_check'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}',proof['regression_check'])):
        raise ValueError('Exact bounded correction proof required')
    for key in ('preparation_digest','regression_receipt_digest','validation_digest'):
        if not isinstance(proof[key],str) or not HEX64.fullmatch(proof[key]):raise ValueError('Invalid correction digest')
    for key in ('regression_candidate','correction_candidate','correction_tree'):
        if not isinstance(proof[key],str) or not SHA.fullmatch(proof[key]):raise ValueError('Invalid correction revision')
    for key in ('author_execution','review_execution'):
        try:
            if str(uuid.UUID(proof[key]))!=proof[key]:raise ValueError()
        except (TypeError,ValueError,AttributeError):raise ValueError('Separate live correction executions required') from None
    if proof['author_execution']==proof['review_execution']:raise ValueError('Correction author cannot review itself')
    if proof['regression_candidate']==proof['correction_candidate']:raise ValueError('Distinct regression and correction required')


def sha_blob(text):
    b=text.encode()
    return hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()

class GhTransport:
    """Publisher-only transport. No inherited API/GitHub tokens; use separate OS account."""
    def request(self,method,path,payload=None):
        env={k:os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL") if k in os.environ}
        cmd=["gh","api","--hostname","github.com","--method",method,path]
        if payload is not None:cmd+=["--input","-"]
        try:
            r=subprocess.run(cmd,input=canonical(payload) if payload is not None else None,capture_output=True,env=env,timeout=60)
        except (OSError,subprocess.TimeoutExpired):
            raise Unreachable("GitHub request unavailable or outcome uncertain; do not retry blindly") from None
        if r.returncode:
            raise request_failed("GitHub request failed or outcome uncertain; inspect privately before any retry",r.stderr)
        return json.loads(r.stdout)

def leaves(tree):
    if not isinstance(tree,dict) or tree.get("truncated") is not False or not isinstance(tree.get("tree"),list):
        raise ValueError("Incomplete remote tree")
    result={}
    for item in tree["tree"]:
        if item.get("type")=="tree":continue
        path=item["path"]
        if path in result or not SHA.fullmatch(item["sha"]):
            raise ValueError("Unexpected remote tree entry")
        result[path]=(item["mode"],item["type"],item["sha"])
    return result

def _private_record(path):
    info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
            or info.st_mode&0o077 or info.st_size>32_000):
        raise ValueError("Publication journal must be a bounded private regular file")
    return json.loads(path.read_bytes())


def _sync_directory(path):
    fd=os.open(path,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def _save_journal(path,record):
    # The operation lock covers replacement; readers never observe a partial step.
    if path.exists() or path.is_symlink():_private_record(path)
    fd,name=tempfile.mkstemp(prefix=".publication-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as handle:
            handle.write(canonical(record));handle.flush();os.fsync(handle.fileno())
        os.replace(name,path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(name):os.unlink(name)


@contextmanager
def _publication_lock(path):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                or info.st_nlink!=1 or info.st_mode&0o077):
            raise ValueError("Unsafe publication lock")
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError("Another publisher owns this operation") from None
        yield
    finally:os.close(fd)


def _journal(path,plan,approved,repo_id):
    if not path.exists() and not path.is_symlink():return None
    record=_private_record(path)
    fixed={"schema":2,"plan_sha256":approved,"repository_id":repo_id,
           "repository":plan["repository"],"base":plan["base_sha"],"branch":plan["branch"]}
    if (not isinstance(record,dict) or set(record)!=set(fixed)|{"claim_id","steps","receipt"}
            or any(type(record[k]) is not type(v) or record[k]!=v for k,v in fixed.items())):
        raise ValueError("Legacy, changed or invalid publication journal; inspect without replay")
    try:
        if str(uuid.UUID(record["claim_id"]))!=record["claim_id"]:raise ValueError()
    except (ValueError,TypeError,AttributeError):raise ValueError("Invalid publication claim") from None
    steps=record["steps"];order=("tree","commit","ref","pr")
    if not isinstance(steps,dict) or set(steps)!=set(order[:len(steps)]):
        raise ValueError("Invalid publication step history")
    for i,name in enumerate(order[:len(steps)]):
        step=steps[name]
        if (not isinstance(step,dict) or set(step)!={"state","request_digest","identity"}
                or step["state"] not in ("intent","observed","verified")
                or not isinstance(step["request_digest"],str) or not HEX64.fullmatch(step["request_digest"])
                or (i<len(steps)-1 and step["state"]!="verified")):
            raise ValueError("Invalid publication step")
        value=step["identity"]
        if step["state"]=="intent":valid=value is None
        elif name=="pr":valid=type(value) is int and value>0
        elif name=="ref":valid=(isinstance(value,dict) and set(value)=={"ref","sha"}
                                and value["ref"]=="refs/heads/"+plan["branch"]
                                and isinstance(value["sha"],str) and SHA.fullmatch(value["sha"]))
        else:valid=isinstance(value,str) and SHA.fullmatch(value)
        if not valid:raise ValueError("Invalid publication identity")
    receipt=record["receipt"]
    if receipt is not None:
        expected={"state":"draft_created","plan_sha256":approved,"number":steps.get("pr",{}).get("identity"),
                  "head":steps.get("commit",{}).get("identity"),"base":plan["base_sha"]}
        if (receipt!=expected or len(steps)!=4 or any(s["state"]!="verified" for s in steps.values())
                or type(receipt.get("number")) is not int):
            raise ValueError("Publication receipt does not match verified history")
    return record


def _save_receipt(folder,approved,receipt):
    path=folder/(approved+".receipt.json")
    if path.exists() or path.is_symlink():
        if _private_record(path)!=receipt:raise ValueError("Existing publication receipt changed")
    else:
        _save_journal(path,receipt)


def publish(bundle,approved,*,repo_id,state,transport,allow_ci,now=None,no_hosted_ci_digest=None,authorize=None):
    """Owner-approved draft; uncertain steps reconcile without repeating their POST."""
    if type(allow_ci) is not bool or type(repo_id) is not int or repo_id<1:
        raise ValueError("Explicit spending mode and stable private repo ID required")
    # Identity validation never extends send authorization. Existing claims may
    # reconcile already-attempted work with GETs after expiry; every new POST
    # independently requires a live approval immediately before transport.
    plan=_verified_bundle_identity(bundle,approved)
    if plan["format"]==3 and not callable(authorize):
        raise ValueError("Correction publication requires current enrolled controller authorization")
    if plan["format"] in (2,3):
        if allow_ci or no_hosted_ci_digest!=plan["workflow_tree_digest"]:
            raise ValueError("Exact operator-reviewed no-hosted-CI workflow policy required")
    elif not allow_ci or no_hosted_ci_digest is not None:
        raise ValueError("Legacy publication requires explicit CI-cost acknowledgment")
    folder=private_directory(state)
    lane=digest(canonical({"repository_id":repo_id,"repository":plan["repository"].lower(),"branch":plan["branch"]}))
    with _publication_lock(folder/(lane+".lock")):
        return _publish_locked(plan,approved,repo_id,folder,transport,folder/(lane+".claim"),now,authorize)


def _publish_locked(plan,approved,repo_id,folder,transport,claim_path,now,authorize):
    journal=folder/(approved+".json")
    record=_journal(journal,plan,approved,repo_id)
    claim_binding={"schema":1,"plan_sha256":approved,"repository_id":repo_id,
                   "repository":plan["repository"],"branch":plan["branch"]}
    if claim_path.exists() or claim_path.is_symlink():
        claim=_private_record(claim_path)
        if (not isinstance(claim,dict) or set(claim)!=set(claim_binding)|{"claim_id"}
                or any(type(claim[k]) is not type(v) or claim[k]!=v for k,v in claim_binding.items())
                or record is None or claim["claim_id"]!=record["claim_id"]):
            raise ValueError("Branch belongs to another or incomplete publication claim; inspect without replay")
    elif record is not None:
        raise ValueError("Publication claim missing; inspect without replay")
    def check_expiry():
        _require_live_approval(plan,now)
    if record is None:
        check_expiry()
    if record is not None and record["receipt"] is not None:
        _save_receipt(folder,approved,record["receipt"])
        return record["receipt"]
    prefix="repos/"+plan["repository"]
    api=lambda method,suffix,data=None:transport.request(method,prefix+suffix,data)
    repo=api("GET","")
    if repo.get("id")!=repo_id or repo.get("full_name")!=plan["repository"] or repo.get("private") is not True or repo.get("archived") is not False:
        raise ValueError("Target must be the exact allowlisted, non-archived private repository")
    no_ci=plan["format"] in (2,3)
    if no_ci and repo.get("default_branch")!=plan["base_branch"]:
        raise ValueError("No-hosted-CI policy requires the reviewed default branch as target")
    def check_base():
        if no_ci:
            current_repo=api("GET","")
            if (current_repo.get("id")!=repo_id or current_repo.get("full_name")!=plan["repository"]
                    or current_repo.get("private") is not True or current_repo.get("archived") is not False
                    or current_repo.get("default_branch")!=plan["base_branch"]):
                raise ValueError("Repository or reviewed default branch changed before publication")
        ref=api("GET","/git/ref/heads/"+quote(plan["base_branch"],safe="/"))
        if ref.get("object",{}).get("sha")!=plan["base_sha"]:
            raise ValueError("Remote base changed; new owner review required")
    requested=record is not None and "pr" in record["steps"]
    # Once the PR was requested only reads remain, so newer code on the base no longer matters.
    if requested:return _reconcile_pr(plan,approved,repo_id,folder,journal,record,api)
    check_base()
    base=api("GET","/git/commits/"+plan["base_sha"])
    if base.get("sha")!=plan["base_sha"] or not SHA.fullmatch(base.get("tree",{}).get("sha","")):
        raise ValueError("Remote base commit mismatch")
    tree_sha=base["tree"]["sha"]
    old=leaves(api("GET","/git/trees/"+tree_sha+"?recursive=1"))
    if no_ci:
        from .integration import workflow_digest
        if workflow_digest(old)!=plan["workflow_tree_digest"]:
            raise ValueError("Remote workflow tree differs from the operator-reviewed spending policy")
        if any(path.startswith(".github/workflows/") for path in plan["scope"]):
            raise ValueError("No-hosted-CI publication cannot change workflow configuration")
    import base64
    originals={}
    for path in plan["scope"]:
        entry=old.get(path)
        if not entry or entry[:2]!=("100644","blob"):
            raise ValueError("Remote original is not an approved regular file")
        blob=api("GET","/git/blobs/"+entry[2])
        if blob.get("encoding")!="base64" or blob.get("sha")!=entry[2]:
            raise ValueError("Remote blob mismatch")
        text=checked_text(base64.b64decode(blob["content"],validate=False))
        if sha_blob(text)!=entry[2]:raise ValueError("Remote blob integrity mismatch")
        originals[path]=text
    expected=materialize_replacements(originals,plan["patch"].encode())
    if expected!=plan["files"]:raise ValueError("Approved patch and replacement bytes differ")
    if record is None:
        matches=api("GET","/git/matching-refs/heads/"+quote(plan["branch"],safe="/"))
        if not isinstance(matches,list) or any(r.get("ref")=="refs/heads/"+plan["branch"] for r in matches):
            raise ValueError("Draft branch already exists or ref lookup incomplete")
        check_expiry()
        claim_id=str(uuid.uuid4())
        write_new(claim_path,canonical({**claim_binding,"claim_id":claim_id}));_sync_directory(folder)
        record={"schema":2,"plan_sha256":approved,"repository_id":repo_id,"repository":plan["repository"],
                "base":plan["base_sha"],"branch":plan["branch"],"claim_id":claim_id,"steps":{},"receipt":None}
        _save_journal(journal,record)

    def send(name,suffix,payload):
        request_digest=digest(canonical({"method":"POST","path":prefix+suffix,"payload":payload}))
        step=record["steps"].get(name)
        if step is not None:
            if step["request_digest"]!=request_digest:raise ValueError("Publication request changed")
            return step
        check_base();check_expiry()
        if authorize is not None:authorize()
        # VM evidence inspection can be slow; bind the remote state again after it.
        check_base();check_expiry()
        step={"state":"intent","request_digest":request_digest,"identity":None}
        record["steps"][name]=step
        _save_journal(journal,record)
        check_expiry()
        response=api("POST",suffix,payload)
        if name in ("tree","commit"):
            value=response.get("sha")
            if not isinstance(value,str) or not SHA.fullmatch(value):raise ValueError("Object outcome unknown; retain send intent")
        elif name=="ref":
            value={"ref":response.get("ref"),"sha":response.get("object",{}).get("sha")}
            if (not isinstance(value["ref"],str) or len(value["ref"])>256
                    or not isinstance(value["sha"],str) or not SHA.fullmatch(value["sha"])):
                raise ValueError("Ref outcome unknown; retain send intent")
        else:
            value=response.get("number")
            if type(value) is not int or value<1:raise ValueError("PR outcome unknown; retain send intent")
        step.update(state="observed",identity=value)
        _save_journal(journal,record)
        return step

    def verified(step,value):
        if step["state"]=="intent":
            step.update(state="observed",identity=value);_save_journal(journal,record)
        if step["identity"]!=value:raise ValueError("Publication identity changed during reconciliation")
        step["state"]="verified";_save_journal(journal,record)

    tree_step=send("tree","/git/trees",{"base_tree":tree_sha,"tree":[{"path":f["path"],"mode":"100644","type":"blob","content":f["replacement"]} for f in expected]})
    new_tree=tree_step["identity"]
    if new_tree is None:raise ValueError("Unconfirmed tree identity; inspect without replay")
    new=leaves(api("GET","/git/trees/"+new_tree+"?recursive=1"))
    desired=dict(old)
    for f in expected:desired[f["path"]]=("100644","blob",sha_blob(f["replacement"]))
    if new!=desired:raise ValueError("New tree contains unexpected differences")
    if plan["format"]==3 and new_tree!=plan["correction"]["correction_tree"]:
        raise ValueError("Published tree differs from the validated correction")
    verified(tree_step,new_tree)

    title,body=_pr_text(plan);skip=" [skip ci]" if no_ci else ""
    commit_request=lambda text:{"message":text+skip,"tree":new_tree,"parents":[plan["base_sha"]]}
    payload=commit_request(title);sent=record["steps"].get("commit");before=commit_request(f"KikiOps scoped proposal #{plan['author_task']}")
    # A commit that an older version already requested keeps its text, because its request is never sent again.
    if sent and sent["request_digest"]==digest(canonical({"method":"POST","path":prefix+"/git/commits","payload":before})):payload=before
    message=payload["message"];commit_step=send("commit","/git/commits",payload)
    head=commit_step["identity"]
    if head is None:raise ValueError("Unconfirmed commit identity; inspect without replay")
    commit=api("GET","/git/commits/"+head)
    if commit.get("sha")!=head or commit.get("tree",{}).get("sha")!=new_tree or [p.get("sha") for p in commit.get("parents",[])]!=[plan["base_sha"]]:
        raise ValueError("New commit verification failed")
    if no_ci and commit.get("message")!=message:
        raise ValueError("Skip instruction missing or changed in published commit")
    verified(commit_step,head)

    ref_step=send("ref","/git/refs",{"ref":"refs/heads/"+plan["branch"],"sha":head})
    ref=api("GET","/git/ref/heads/"+quote(plan["branch"],safe="/"))
    ref_identity={"ref":"refs/heads/"+plan["branch"],"sha":head}
    if ref.get("ref")!=ref_identity["ref"] or ref.get("object",{}).get("sha")!=head:
        raise ValueError("Created branch outcome uncertain; stop without retry")
    verified(ref_step,ref_identity)

    send("pr","/pulls",{"title":title,"body":body,"head":plan["branch"],"base":plan["base_branch"],"draft":True})
    return _reconcile_pr(plan,approved,repo_id,folder,journal,record,api,base=plan["base_sha"])


class TakenOver(ValueError):
    """A person closed, merged, retargeted or pushed to this PR. It is theirs now."""
    def __init__(self,number):
        super().__init__(f"PR #{number} was changed by someone else")
        self.number=number


def _reconcile_pr(plan,approved,repo_id,folder,journal,record,api,base=None):
    """Find and verify the one requested PR. Reads GitHub only."""
    steps=record["steps"];pr_step=steps["pr"]
    if any(steps.get(name,{}).get("state")!="verified" for name in ("tree","commit","ref")):
        raise ValueError("PR requested before its commit was verified; inspect without replay")
    head=steps["commit"]["identity"]
    def pr_identity(pr):
        if (not isinstance(pr,dict) or type(pr.get("number")) is not int or pr["number"]<1
                or pr.get("head",{}).get("ref")!=plan["branch"]
                or any(pr.get(side,{}).get("repo",{}).get("id")!=repo_id for side in ("head","base"))):
            raise ValueError("Draft PR identity uncertain; inspect without retry")
        exact=(pr.get("state")=="open" and pr.get("head",{}).get("sha")==head and pr.get("base",{}).get("ref")==plan["base_branch"])
        # Straight after sending, anything unexpected is an error. Later, a person may have acted.
        if base is None and not exact:raise TakenOver(pr["number"])
        if not exact or base is not None and (pr.get("draft") is not True or pr.get("base",{}).get("sha")!=base):
            raise ValueError("Draft PR identity uncertain; inspect without retry")
        return pr["number"]
    number=pr_step["identity"]
    if number is None:
        query="/pulls?state=all&head="+quote(plan["repository"].split("/")[0]+":"+plan["branch"],safe="")+"&per_page=100"
        matches=api("GET",query)
        if not isinstance(matches,list) or len(matches)!=1:raise ValueError("PR lookup absent or ambiguous; retain send intent")
        number=pr_identity(matches[0])
    pr=api("GET",f"/pulls/{number}")
    if pr_identity(pr)!=number:raise ValueError("Draft PR number changed")
    pr_step.update(state="verified",identity=number);_save_journal(journal,record)
    receipt={"state":"draft_created","plan_sha256":approved,"number":number,"head":head,"base":plan["base_sha"]}
    record["receipt"]=receipt;_save_journal(journal,record)
    _save_receipt(folder,approved,receipt)
    return receipt

def publish_from_files(config_path, bundle_path, approved, allow_ci, transport=None,*,no_hosted_ci=False):
    """Operator entry point, with opt-in and allowlist in a separate private config."""
    def read_private(path,limit):
        path=path.expanduser()
        if path.is_symlink() or not path.is_file() or path.stat().st_mode&0o077 or path.stat().st_size>limit:
            raise ValueError("Publisher inputs must be bounded private regular files (0600)")
        return json.loads(path.read_bytes())
    raw=read_private(config_path,32_000)
    if not isinstance(raw,dict) or raw.get("enabled") is not True:
        raise ValueError("Draft publishing is disabled in separate operator config")
    if type(no_hosted_ci) is not bool or type(allow_ci) is not bool or no_hosted_ci==allow_ci:
        raise ValueError("Select exactly one reviewed publication spending mode")
    bundle=read_private(bundle_path,MAX_BUNDLE)
    plan=_verified_bundle_identity(bundle,approved)
    workflow_digest=None
    if no_hosted_ci:
        policies=raw.get("no_hosted_ci_workflows",{})
        policy=policies.get(plan["repository"]) if isinstance(policies,dict) else None
        if (not isinstance(policy,dict) or set(policy)!={"workflow_tree_digest","publication_events"}
                or policy["publication_events"]!="push_pull_request_only"
                or plan["format"] not in (2,3) or policy["workflow_tree_digest"]!=plan["workflow_tree_digest"]):
            raise ValueError("Operator must review exact workflows and all publication-triggered events")
        workflow_digest=policy["workflow_tree_digest"]
    allowed=raw.get("allowed_repositories",{})
    if not isinstance(allowed,dict) or type(allowed.get(plan["repository"])) is not int:
        raise ValueError("Draft repo and stable ID are not allowlisted")
    state=Path(raw["state"]).expanduser().resolve()
    source=Path(__file__).resolve().parent.parent
    if state==source or source in state.parents or state==bundle_path.expanduser().resolve().parent:
        raise ValueError("Publisher state must be outside public source and draft input directory")
    return publish(bundle,approved,repo_id=allowed[plan["repository"]],state=state,
                   transport=transport or GhTransport(),allow_ci=allow_ci,no_hosted_ci_digest=workflow_digest)


def _enrolled_export(envelope,enrollment):
    """Host enrollment owns destination and controller identity, never model output."""
    from .config import integer,NAME
    fields={"schema","controller_id","project","author_task","approval_digest","repository",
            "repository_id","account_id","workflow_tree_digest","publication_events"}
    if (not isinstance(enrollment,dict) or set(enrollment)!=fields or type(enrollment["schema"]) is not int
            or enrollment["schema"]!=1 or enrollment["publication_events"]!="push_pull_request_only"
            or not isinstance(enrollment["project"],str)
            or not NAME.fullmatch(enrollment["project"])):
        raise ValueError("Explicit bounded host publication enrollment required")
    try:
        if str(uuid.UUID(enrollment["controller_id"]))!=enrollment["controller_id"]:raise ValueError()
    except (ValueError,TypeError,AttributeError):raise ValueError("Canonical controller identity required") from None
    for key in ("author_task","repository_id","account_id"):integer(enrollment[key],1,2**63-1,key)
    for key in ("approval_digest","workflow_tree_digest"):
        if not isinstance(enrollment[key],str) or not HEX64.fullmatch(enrollment[key]):raise ValueError("Exact host enrollment digest required")
    fixed={k:enrollment[k] for k in ("schema","controller_id","project","author_task","approval_digest")}
    if (not isinstance(envelope,dict) or set(envelope)!=set(fixed)|{"bundle"}
            or any(type(envelope[k]) is not type(v) or envelope[k]!=v for k,v in fixed.items())
            or len(canonical(envelope))>MAX_BUNDLE+2000):
        raise ValueError("VM export differs from exact host enrollment")
    bundle=envelope["bundle"];plan=_verified_bundle_identity(bundle,bundle.get("plan_sha256") if isinstance(bundle,dict) else None)
    if (plan["format"]!=3 or plan["repository"]!=enrollment["repository"]
            or plan["author_task"]!=enrollment["author_task"]
            or plan["workflow_tree_digest"]!=enrollment["workflow_tree_digest"]):
        raise ValueError("VM publication destination or spending policy changed")
    return plan


def publish_enrolled(envelope,enrollment,*,vm,state,transport,now=None):
    """Host-only continuation using the existing non-replaying publication journal."""
    plan=_enrolled_export(envelope,enrollment)
    def authorize():
        current=vm.publication(enrollment["author_task"])
        _enrolled_export(current,enrollment)
        if current!=envelope:raise ValueError("VM publication authority/evidence changed before send")
        if transport.request("GET","user").get("id")!=enrollment["account_id"]:
            raise ValueError("Enrolled GitHub account changed")
    return publish(envelope["bundle"],envelope["bundle"]["plan_sha256"],repo_id=enrollment["repository_id"],
                   state=state,transport=transport,allow_ci=False,now=now,
                   no_hosted_ci_digest=plan["workflow_tree_digest"],authorize=authorize)


def run_enrolled(path):
    """Read a private fixed Lima/host policy; retain the exact export for GET recovery."""
    from .config import read_private
    from .merge_broker import outside_source,LimaBridge
    outside_source(path)
    raw=json.loads(read_private(path,32_000))
    keys={"schema","state","limactl","vm","source","config","project","enrollment"}
    if not isinstance(raw,dict) or set(raw)!=keys or type(raw["schema"]) is not int or raw["schema"]!=1:
        raise ValueError("Invalid host publication configuration")
    state=outside_source(raw["state"])
    if state==path.resolve().parent or raw["project"]!=raw["enrollment"]["project"]:
        raise ValueError("Distinct host state and exact enrolled project required")
    return publish_next(LimaBridge(raw),raw["enrollment"],private_directory(state),GhTransport())


def never_requested(enrollment,folder,*,withdrawn,transport,now=None):
    """Whether this publication ended without a PR. Uncertainty always answers no.

    The journal is written before every request, so a missing PR step proves the
    PR was never asked for. A lost PR response needs an expired approval, after
    which nothing can be sent, and a complete lookup showing that none exists.
    """
    from .config import read_private
    saved=folder/(digest(canonical(enrollment))+".export.json")
    if not (saved.exists() or saved.is_symlink()):return withdrawn
    envelope=json.loads(read_private(saved,MAX_BUNDLE+2000));plan=_enrolled_export(envelope,enrollment)
    approved=envelope["bundle"]["plan_sha256"];repo_id=enrollment["repository_id"]
    lane=digest(canonical({"repository_id":repo_id,"repository":plan["repository"].lower(),"branch":plan["branch"]}))
    with _publication_lock(folder/(lane+".lock")):record=_journal(folder/(approved+".json"),plan,approved,repo_id)
    expired=plan["expires_at"]<=(time.time() if now is None else now);steps=record["steps"] if record else {}
    if "pr" not in steps:return withdrawn or expired or any(step["state"]=="intent" for step in steps.values())
    # GitHub may list a PR some time after a request that timed out, so wait well past the last possible send.
    if steps["pr"]["identity"] is not None or plan["expires_at"]+3600>(time.time() if now is None else now):return False
    found=transport.request("GET","repos/"+plan["repository"]+"/pulls?state=all&head="+quote(plan["repository"].split("/")[0]+":"+plan["branch"],safe="")+"&per_page=100")
    # One that a person already closed has ended too.
    return isinstance(found,list) and all(isinstance(p,dict) and p.get("state")=="closed" and p.get("merged_at","") is None for p in found)


def publish_next(bridge,enrollment,folder,transport):
    """Publish one enrolled correction, or finish the same send after any interruption."""
    from .config import read_private
    saved=folder/(digest(canonical(enrollment))+".export.json")
    if saved.exists() or saved.is_symlink():
        envelope=json.loads(read_private(saved,MAX_BUNDLE+2000))
    else:
        envelope=bridge.publication(enrollment["author_task"])
        _enrolled_export(envelope,enrollment)
        write_new(saved,canonical(envelope));_sync_directory(folder)
    receipt=publish_enrolled(envelope,enrollment,vm=bridge,state=folder,transport=transport)
    if bridge.ack_publication(enrollment["author_task"],enrollment["approval_digest"],receipt)!=receipt:
        raise ValueError("VM publication acknowledgment differs; retain host journal")
    return receipt
