"""Patch-only proposal boundary. Never writes to a managed repository."""
from __future__ import annotations
from dataclasses import dataclass
import difflib
import hashlib
import os
from pathlib import Path
import re
import subprocess
import stat
import tempfile
from .github import SHA
from .dependency_paths import classify as dependency_path

MAX_FILE = 32_000
MAX_PATCH = 80_000
MAX_FILES = 10
PATH = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,239}$")
DENIED = {"node_modules","vendor","dist","build","infra","terraform","deploy","deployment","ci","secrets","credentials"}
DENIED_NAMES = {"dockerfile","makefile","package.json","package-lock.json","pnpm-lock.yaml","yarn.lock","pubspec.yaml","pubspec.lock","pyproject.toml","requirements.txt","gemfile","gemfile.lock","cargo.toml","cargo.lock","pom.xml","build.gradle","gradle.properties","agents.md","security.md"}

@dataclass(frozen=True)
class ProposalOutcome:
    report: dict
    manifest: dict

def digest(data):
    return hashlib.sha256(data).hexdigest()

def check_path(name):
    if not isinstance(name,str) or not PATH.fullmatch(name):
        raise ValueError("Patch path must be a simple repository-relative file")
    parts = name.split("/")
    if any(not p or p in (".","..") or p.startswith(".") or p.lower() in DENIED for p in parts):
        raise ValueError("Protected or noncanonical patch path")
    leaf=parts[-1].lower()
    if dependency_path(name) is not None:raise ValueError("Dependency/build manifest requires dedicated review")
    if leaf in DENIED_NAMES or leaf.endswith((".lock",".pem",".key",".p12",".jks",".keystore",".exe",".dll",".so",".sh",".yml",".yaml")) or any(t in leaf for t in ("secret","credential","password","token")):
        raise ValueError("Sensitive, executable or build/configuration file excluded")
    return name

def check_scope(paths):
    if not isinstance(paths,(list,tuple)) or not 1<=len(paths)<=MAX_FILES:
        raise ValueError("Specify one to ten explicit files")
    clean=[check_path(p) for p in paths]
    if len(set(clean))!=len(clean):
        raise ValueError("Duplicate scope path")
    return sorted(clean)

def check_files(paths,files,defect=None):
    """The files a patch really covers: exactly its scope, or for a repair of the base any files within it."""
    from .defects import repaired_checks
    files=check_scope(files)
    if repaired_checks(defect):
        if any(not any(name==p or name.startswith(p+"/") for p in paths) for name in files):raise ValueError("Repair left its approved areas")
    elif files!=check_scope(paths):raise ValueError("Patch files differ from the approved scope")
    return files

def checked_text(data):
    if len(data)>MAX_FILE or not data or not data.endswith(b"\n") or b"\x00" in data or b"\r" in data:
        raise ValueError("Only bounded, LF-terminated UTF-8 text files are supported")
    return data.decode("utf-8")

def read_scoped(project,head,paths,git):
    if not isinstance(head,str) or not SHA.fullmatch(head):
        raise ValueError("Exact committed revision required")
    if git(project.path,"rev-parse",f"{head}^{{commit}}").decode().strip()!=head:
        raise ValueError("Local revision mismatch")
    result={}
    for p in check_scope(paths):
        row=git(project.path,"ls-tree","-z",head,"--",p)
        if not row.startswith(b"100644 blob ") or row.count(b"\0")!=1 or row.split(b"\t",1)[1]!=p.encode()+b"\0":
            raise ValueError("Scope must target an existing non-executable regular Git blob")
        blob=git(project.path,"cat-file","blob",f"{head}:{p}")
        result[p]=checked_text(blob)
    return result

def patch_schema():
    return {"type":"object","additionalProperties":False,"required":["summary","changes","evidence"],
            "properties":{"summary":{"type":"string"},"evidence":{"type":"array","items":{"type":"string"}},
                          "changes":{"type":"array","items":{"type":"object","additionalProperties":False,
                            "required":["path","original_sha256","replacement"],
                            "properties":{"path":{"type":"string"},"original_sha256":{"type":"string"},"replacement":{"type":"string"}}}}}}

def build_patch(originals,response):
    if not isinstance(response,dict) or set(response)!={"summary","changes","evidence"}:
        raise ValueError("Malformed patch proposal")
    if not isinstance(response["summary"],str) or not response["summary"].strip() or not isinstance(response["evidence"],list) or any(not isinstance(e,str) for e in response["evidence"]):
        raise ValueError("Malformed patch report")
    changes=response["changes"]
    if not isinstance(changes,list) or len(changes)>len(originals):
        raise ValueError("Patch exceeds approved scope")
    if any(not isinstance(c,dict) or not isinstance(c.get("path"),str) for c in changes):
        raise ValueError("Invalid change path")
    parts=[];touched=set()
    for change in sorted(changes,key=lambda c:c["path"]):
        if not isinstance(change,dict) or set(change)!={"path","original_sha256","replacement"}:
            raise ValueError("Malformed file change")
        p=check_path(change["path"])
        if p not in originals or p in touched:
            raise ValueError("Unapproved or duplicate patch path")
        touched.add(p)
        old=originals[p]
        if change["original_sha256"]!=digest(old.encode()) or not isinstance(change["replacement"],str):
            raise ValueError("Original content digest mismatch")
        new=checked_text(change["replacement"].encode())
        if not new.strip():raise ValueError("A patch cannot empty a file")
        if new==old:
            continue
        parts.extend(difflib.unified_diff(old.splitlines(keepends=True),new.splitlines(keepends=True),fromfile="a/"+p,tofile="b/"+p))
    patch="".join(parts).encode()
    if len(patch)>MAX_PATCH:
        raise ValueError("Patch too large")
    return patch

def check_applicable(originals,patch):
    """Use an isolated temporary directory. No tests or proposed code are executed."""
    with tempfile.TemporaryDirectory(prefix="kikiops-apply-") as tmp:
        root=Path(tmp)
        for name,content in originals.items():
            p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(content)
        env={"PATH":os.environ.get("PATH","/usr/bin:/bin"),"HOME":tmp,"GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"}
        p=subprocess.run(["git","-C",tmp,"apply","--check","-"],input=patch,env=env,capture_output=True,timeout=15,check=False)
        if p.returncode:
            raise ValueError("Generated patch did not apply cleanly to exact originals")

def _private_artifact_dir(path):
    info=path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise ValueError("Proposal directory must be owner-only and not a symlink")

def _private_patch(path):
    try:_private_artifact_dir(path.parent)
    except OSError:raise ValueError("Proposal directory absent or unsafe") from None
    try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except OSError:raise ValueError("Proposal file absent or unsafe") from None
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
                or info.st_mode&0o077 or not 0<info.st_size<=MAX_PATCH):
            raise ValueError("Proposal file must be bounded and owner-only")
        with os.fdopen(fd,"rb",closefd=False) as f:data=f.read(MAX_PATCH+1)
        if len(data)>MAX_PATCH:raise ValueError("Proposal artifact too large")
        return data
    finally:os.close(fd)

def persist(state,task,head,paths,patch,originals,*,defect=None):
    if defect is not None:
        from .defects import validate_approval
        defect=validate_approval(task["project"],head,paths,defect)
    artifact_dir=state/"proposals"
    artifact_dir.mkdir(mode=0o700,exist_ok=True)
    _private_artifact_dir(artifact_dir)
    sha=digest(patch)
    path=artifact_dir/(sha+".patch")
    try:
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    except FileExistsError:
        if _private_patch(path)!=patch:raise ValueError("Existing proposal artifact changed")
    else:
        with os.fdopen(fd,"wb") as handle:
            handle.write(patch);handle.flush();os.fsync(handle.fileno())
    manifest={"digest":sha,"head":head,"paths":check_scope(paths),"project":task["project"],
              "author_task":task["id"],"originals":{p:digest(content.encode()) for p,content in originals.items()}}
    if defect is not None:manifest["defect"]=defect
    check_files(manifest["paths"],list(originals),defect)
    return manifest

def load_verified(state,manifest,project):
    fields={"digest","head","paths","project","author_task","originals"}
    if not isinstance(manifest,dict) or set(manifest) not in (fields,fields|{"defect"}) or manifest["project"]!=project:
        raise ValueError("Invalid proposal identity")
    if "defect" in manifest:
        from .defects import validate_approval
        validate_approval(project,manifest["head"],manifest["paths"],manifest["defect"])
    check_files(manifest["paths"],list(manifest["originals"]),manifest.get("defect"))
    sha=manifest["digest"]
    if not isinstance(sha,str) or not re.fullmatch(r"[0-9a-f]{64}",sha):
        raise ValueError("Invalid patch digest")
    path=state/"proposals"/(sha+".patch")
    patch=_private_patch(path)
    if not patch or digest(patch)!=sha:
        raise ValueError("Proposal artifact digest mismatch")
    return patch
