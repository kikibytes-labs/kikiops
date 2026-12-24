"""Explicit owner-gated private-repository draft publication, separate from workers."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote
from .config import REPO
from .github import SHA
from .proposal import build_patch, check_scope, checked_text, digest, load_verified, read_scoped, MAX_PATCH
from .runner import current_base, git, validate
from .privacy import require_clear

HEX64=re.compile(r"^[0-9a-f]{64}$")
BRANCH=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}$")
MAX_BUNDLE=400_000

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

def prepare_bundle(queue,config,task_id,now=None):
    row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
    if not row or row["status"]!="waiting_owner" or row["role"]=="reviewer" or not row["result"]:
        raise ValueError("Author task has no waiting proposal")
    manifest=json.loads(row["result"]).get("proposal")
    if json.loads(row["payload"]).get("kind")!="proposal" or (manifest and "defect" in manifest):
        raise ValueError("Defect proposals cannot enter the automated draft publication path")
    if not manifest or manifest["author_task"]!=task_id:
        raise ValueError("Proposal identity missing")
    project=config.projects.get(row["project"])
    if not project or not project.repository or not REPO.fullmatch(project.repository):
        raise ValueError("Draft target repository not configured")
    if current_base(project)!=manifest["head"]:
        raise ValueError("Local base changed since proposal")
    key="proposal-review:"+str(task_id)+":"+manifest["digest"]
    reviewer=queue.db.execute("SELECT * FROM tasks WHERE project=? AND dedupe=? AND role='reviewer'",(row["project"],key)).fetchone()
    if not reviewer or reviewer["id"]==task_id or reviewer["status"]!="complete" or not reviewer["result"]:
        raise ValueError("Separate completed local review required")
    payload=json.loads(reviewer["payload"])
    if payload!={"kind":"proposal_review","proposal":manifest,"author_task":task_id}:
        raise ValueError("Reviewer did not receive the exact proposal")
    report=validate(json.loads(reviewer["result"]))
    if report["status"]!="complete" or report["risk"]!="LOW":
        raise ValueError("Only LOW review recommendations eligible for owner draft approval")
    raw=load_verified(config.state,manifest,row["project"])
    require_clear(raw)
    originals=read_scoped(project,manifest["head"],manifest["paths"],git)
    if {p:digest(t.encode()) for p,t in originals.items()}!=manifest["originals"]:
        raise ValueError("Exact originals changed")
    changes=materialize_replacements(originals,raw)
    plan={"format":1,"repository":project.repository,"base_branch":project.base,"base_sha":manifest["head"],
          "scope":manifest["paths"],"proposal_digest":manifest["digest"],"patch":raw.decode(),
          "author_task":task_id,"review_task":reviewer["id"],"review_digest":digest(canonical(report)),
          "risk":"LOW","branch":f"kikiops/proposal-{task_id}-{manifest['digest'][:16]}",
          "files":changes,"expires_at":int(time.time() if now is None else now)+86400}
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
    if not isinstance(bundle,dict) or set(bundle)!={"plan","plan_sha256"}:
        raise ValueError("Invalid draft bundle envelope")
    plan=bundle["plan"]
    fields={"format","repository","base_branch","base_sha","scope","proposal_digest","patch","author_task","review_task","review_digest","risk","branch","files","expires_at"}
    if not isinstance(plan,dict) or set(plan)!=fields or plan["format"]!=1:
        raise ValueError("Invalid draft plan")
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
    if plan["risk"]!="LOW" or plan["branch"]!=f"kikiops/proposal-{plan['author_task']}-{plan['proposal_digest'][:16]}" or plan["branch"]==plan["base_branch"]:
        raise ValueError("Invalid branch or risk")
    now=time.time() if now is None else now
    if type(plan["expires_at"]) is not int or not now<plan["expires_at"]<=now+86400:
        raise ValueError("Draft plan expired; prepare fresh evidence")
    if not isinstance(plan["patch"],str) or len(plan["patch"].encode())>MAX_PATCH or digest(plan["patch"].encode())!=plan["proposal_digest"]:
        raise ValueError("Patch digest changed")
    require_clear(plan["patch"].encode())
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
            raise RuntimeError("GitHub request unavailable or outcome uncertain; do not retry blindly") from None
        if r.returncode:
            raise RuntimeError("GitHub request failed or outcome uncertain; inspect privately before any retry")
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

def publish(bundle,approved,*,repo_id,state,transport,allow_ci,now=None):
    """No automatic retries. The only mutation path requires explicit owner approval."""
    if not allow_ci or type(repo_id) is not int or repo_id<1:
        raise ValueError("Explicit CI-cost acknowledgment and stable private repo ID required")
    plan=verify_bundle(bundle,approved,now)
    folder=private_directory(state)
    journal=folder/(approved+".json")
    if journal.exists() or journal.is_symlink():
        raise ValueError("Approval was already attempted; inspect private receipt and remote state")
    prefix="repos/"+plan["repository"]
    api=lambda method,suffix,data=None:transport.request(method,prefix+suffix,data)
    repo=api("GET","")
    if repo.get("id")!=repo_id or repo.get("full_name")!=plan["repository"] or repo.get("private") is not True or repo.get("archived") is not False:
        raise ValueError("Target must be the exact allowlisted, non-archived private repository")
    def check_base():
        ref=api("GET","/git/ref/heads/"+quote(plan["base_branch"],safe="/"))
        if ref.get("object",{}).get("sha")!=plan["base_sha"]:
            raise ValueError("Remote base changed; new owner review required")
    check_base()
    base=api("GET","/git/commits/"+plan["base_sha"])
    if base.get("sha")!=plan["base_sha"] or not SHA.fullmatch(base.get("tree",{}).get("sha","")):
        raise ValueError("Remote base commit mismatch")
    tree_sha=base["tree"]["sha"]
    old=leaves(api("GET","/git/trees/"+tree_sha+"?recursive=1"))
    # Verify remote originals, including unchanged scoped files, against approved patch.
    import base64
    originals={}
    for path in plan["scope"]:
        entry=old.get(path)
        if not entry or entry[:2]!=("100644","blob"):
            raise ValueError("Remote original is not an approved regular file")
        blob=api("GET","/git/blobs/"+entry[2])
        if blob.get("encoding")!="base64" or blob.get("sha")!=entry[2]:
            raise ValueError("Remote blob mismatch")
        data=base64.b64decode(blob["content"],validate=False)
        text=checked_text(data)
        if sha_blob(text)!=entry[2]:
            raise ValueError("Remote blob integrity mismatch")
        originals[path]=text
    expected=materialize_replacements(originals,plan["patch"].encode())
    if expected!=plan["files"]:
        raise ValueError("Approved patch and replacement bytes differ")
    matches=api("GET","/git/matching-refs/heads/"+quote(plan["branch"],safe="/"))
    if not isinstance(matches,list) or any(r.get("ref")=="refs/heads/"+plan["branch"] for r in matches):
        raise ValueError("Draft branch already exists or ref lookup incomplete")
    write_new(journal,canonical({"state":"started","plan_sha256":approved}))
    # From this point any error leaves an unreplayed operation journal.
    check_base()
    tree=api("POST","/git/trees",{"base_tree":tree_sha,"tree":[{"path":f["path"],"mode":"100644","type":"blob","content":f["replacement"]} for f in expected]})
    new_tree=tree.get("sha","")
    if not SHA.fullmatch(new_tree):raise ValueError("New tree identity missing")
    new=leaves(api("GET","/git/trees/"+new_tree+"?recursive=1"))
    desired=dict(old)
    for f in expected:desired[f["path"]]=("100644","blob",sha_blob(f["replacement"]))
    if new!=desired:raise ValueError("New tree contains unexpected differences")
    commit=api("POST","/git/commits",{"message":f"KikiOps scoped proposal #{plan['author_task']}","tree":new_tree,"parents":[plan["base_sha"]]})
    head=commit.get("sha","")
    if not SHA.fullmatch(head) or commit.get("tree",{}).get("sha")!=new_tree or [p.get("sha") for p in commit.get("parents",[])]!=[plan["base_sha"]]:
        raise ValueError("New commit verification failed")
    check_base()
    ref=api("POST","/git/refs",{"ref":"refs/heads/"+plan["branch"],"sha":head})
    if ref.get("ref")!="refs/heads/"+plan["branch"] or ref.get("object",{}).get("sha")!=head:
        raise ValueError("Created branch outcome uncertain; stop without retry")
    check_base()
    pr=api("POST","/pulls",{"title":f"KikiOps scoped proposal #{plan['author_task']}","body":"Owner-approved draft only. No test, merge, or release certification. Review actual diff and required CI independently.","head":plan["branch"],"base":plan["base_branch"],"draft":True})
    if pr.get("draft") is not True or pr.get("head",{}).get("sha")!=head or pr.get("base",{}).get("ref")!=plan["base_branch"] or type(pr.get("number")) is not int:
        raise ValueError("Draft PR outcome uncertain; inspect remotely without retry")
    receipt={"state":"draft_created","plan_sha256":approved,"number":pr["number"],"head":head,"base":plan["base_sha"]}
    # Separate receipt with no private source or model text.
    write_new(folder/(approved+".receipt.json"),canonical(receipt))
    return receipt

def publish_from_files(config_path, bundle_path, approved, allow_ci, transport=None):
    """Operator entry point, with opt-in and allowlist in a separate private config."""
    def read_private(path,limit):
        path=path.expanduser()
        if path.is_symlink() or not path.is_file() or path.stat().st_mode&0o077 or path.stat().st_size>limit:
            raise ValueError("Publisher inputs must be bounded private regular files (0600)")
        return json.loads(path.read_bytes())
    raw=read_private(config_path,32_000)
    if not isinstance(raw,dict) or raw.get("enabled") is not True:
        raise ValueError("Draft publishing is disabled in separate operator config")
    if not allow_ci:
        raise ValueError("Confirm applicable CI is covered by existing allowance and explicitly acknowledge trigger")
    bundle=read_private(bundle_path,MAX_BUNDLE)
    plan=verify_bundle(bundle,approved)
    allowed=raw.get("allowed_repositories",{})
    if not isinstance(allowed,dict) or type(allowed.get(plan["repository"])) is not int:
        raise ValueError("Draft repo and stable ID are not allowlisted")
    state=Path(raw["state"]).expanduser().resolve()
    source=Path(__file__).resolve().parent.parent
    if state==source or source in state.parents or state==bundle_path.expanduser().resolve().parent:
        raise ValueError("Publisher state must be outside public source and draft input directory")
    return publish(bundle,approved,repo_id=allowed[plan["repository"]],state=state,
                   transport=transport or GhTransport(),allow_ci=allow_ci)
