"""Materialize exact regular Git blobs, not an export-filtered archive."""
from __future__ import annotations
import hashlib
import os
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import unicodedata

from .github import SHA
from .revisions import local_git_env, local_objects
from .config import MAX_SNAPSHOT_FILES, MAX_SNAPSHOT_MB, integer
from .host_security import storage_preflight
from .privacy import require_clear

MAX_FILES=MAX_SNAPSHOT_FILES
MAX_COMMIT_BYTES=65536
MAX_HISTORY_OBJECTS=200_000
MAX_HISTORY_MB=4096
HISTORY_LIMITS={"max_objects":MAX_HISTORY_OBJECTS,"max_pack_mb":MAX_HISTORY_MB,"max_unpacked_mb":MAX_HISTORY_MB}
HISTORY_SUMMARY=("objects","unpacked_bytes","inventory_digest","pack_bytes","pack_sha256","pack_checksum")


def git_read(project, args, *, data=None, stdout=subprocess.PIPE, timeout=60):
    result=subprocess.run(["git","-C",str(project.path),*args],input=data,stdout=stdout,
                          stderr=subprocess.DEVNULL,env=local_git_env(),timeout=timeout,check=False)
    if result.returncode:
        raise ValueError("Required local Git evidence unavailable; no remote fallback")
    return result.stdout


def candidate_paths(project, candidate, base):
    if not SHA.fullmatch(candidate) or (base is not None and not SHA.fullmatch(base)):
        raise ValueError("Exact commit SHA(s) required")
    if not local_objects(project,[candidate]+([base] if base else []),complete_history=bool(base)):
        raise ValueError("Exact local commit(s) and complete comparison history required")
    if base is None:
        return False, []
    ancestor=subprocess.run(["git","-C",str(project.path),"merge-base","--is-ancestor",base,candidate],
                            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,
                            env=local_git_env(),check=False)
    if ancestor.returncode not in (0,1):
        raise ValueError("Candidate ancestry unavailable")
    if ancestor.returncode:
        return False, []
    raw=git_read(project,["diff","--name-only","--no-renames","-z",base,candidate,"--"])
    return True,[name.decode("utf-8") for name in raw.split(b"\0") if name]


def safe_path(raw):
    path=raw.decode("utf-8")
    p=PurePosixPath(path)
    if (not path or p.is_absolute() or str(p)!=path or any(x in (".","..") or x.casefold()==".git" for x in p.parts)
            or "\\" in path or any(ord(c)<32 or ord(c)==127 for c in path)):
        raise ValueError("Unsupported Git path in validation snapshot")
    return p


def materialize(project, candidate, destination, *, max_bytes, max_files=MAX_FILES):
    try:
        return _materialize(project,candidate,destination,max_bytes=max_bytes,max_files=max_files)
    except OSError:
        # A Git pathname may itself contain a credential. Never surface it in
        # filesystem diagnostics, including failures before content screening.
        raise ValueError("Snapshot filesystem operation failed; source remains blocked (path not logged)") from None


def _materialize(project, candidate, destination, *, max_bytes, max_files):
    """Use blob IDs and exact bytes, refusing special files/submodules/oversized input."""
    integer(max_bytes,1,MAX_SNAPSHOT_MB*1024*1024,"max_bytes")
    integer(max_files,1,MAX_FILES,"max_files")
    if not SHA.fullmatch(candidate) or not local_objects(project,[candidate]):
        raise ValueError("Exact local candidate required")
    entries,prefixes=tree_entries(project,candidate,max_files=max_files)
    request="".join(oid+"\n" for _,_,oid in entries).encode("ascii")
    info=git_read(project,["cat-file","--batch-check"],data=request).splitlines()
    if len(info)!=len(entries):raise ValueError("Missing blob metadata")
    sizes=[];total=0

    for (_,_,oid),line in zip(entries,info):
        parts=line.decode("ascii").split()
        if len(parts)!=3 or parts[:2]!=[oid,"blob"] or not parts[2].isdigit():
            raise ValueError("Exact blob metadata unavailable")
        size=int(parts[2]);total+=size;sizes.append(size)
        if total>max_bytes:raise ValueError("Snapshot exceeds configured byte limit")
    # cat-file's temporary stream and the extracted files coexist. Count each
    # path's bytes even for duplicate blobs, plus stream framing, directories
    # and per-file allocation slack (including empty files).
    framing=sum(len(f"{oid} blob {size}\n".encode("ascii"))+1 for (_,_,oid),size in zip(entries,sizes))
    storage_preflight(destination.parent,required_bytes=2*total+framing,
                      allocation_units=len(prefixes)+2)
    destination.mkdir(mode=0o700)
    # Data is bounded before materialization. Git output is private and never committed.
    with tempfile.TemporaryFile(dir=destination.parent) as stream:
        git_read(project,["cat-file","--batch"],data=request,stdout=stream,timeout=120)
        stream.seek(0)
        for (path,mode,oid),size in zip(entries,sizes):
            if stream.readline(128)!=f"{oid} blob {size}\n".encode("ascii"):
                raise ValueError("Blob stream differs from exact tree")
            target=destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            h=hashlib.sha1(f"blob {size}\0".encode("ascii"),usedforsecurity=False)
            remaining=size
            with target.open("xb") as f:
                while remaining:
                    data=stream.read(min(remaining,1024*1024))
                    if not data:raise ValueError("Incomplete Git blob")
                    remaining-=len(data);h.update(data);f.write(data)
            if stream.read(1)!=b"\n" or h.hexdigest()!=oid:
                raise ValueError("Git blob identity mismatch")
            target.chmod(0o700 if mode=="100755" else 0o600)
        if stream.read(1):raise ValueError("Unexpected extra blob data")
    return len(entries), total


def tree_entries(project, candidate, *, max_files=MAX_FILES):
    raw=git_read(project,["ls-tree","-rz","--full-tree",candidate])
    entries=[];seen=set();prefixes={}
    for item in raw.split(b"\0"):
        if not item:continue
        meta,name=item.split(b"\t",1)
        mode,kind,oid=meta.decode("ascii").split()
        path=safe_path(name)
        if mode not in ("100644","100755") or kind!="blob" or not SHA.fullmatch(oid):
            raise ValueError("Validation supports regular committed files only; symlink/submodule requires manual validation")
        # Conservative macOS case/normalization collisions fail before execution.
        folded=unicodedata.normalize("NFC",str(path)).casefold()
        if folded in seen:raise ValueError("Colliding Git paths")
        seen.add(folded)
        for count in range(1,len(path.parts)+1):
            original="/".join(path.parts[:count])
            normalized=unicodedata.normalize("NFC",original).casefold()
            if normalized in prefixes and prefixes[normalized]!=original:
                raise ValueError("Colliding Git directory/file names")
            prefixes[normalized]=original
        entries.append((path,mode,oid))
        if len(entries)>max_files:raise ValueError("Snapshot file count exceeds configured limit")
    if not entries:raise ValueError("Empty candidate cannot be validated")
    return entries,prefixes


def validate_commit_evidence(raw, candidate, tree):
    """Bound and screen an exact commit object before crossing the sandbox boundary."""
    if (not isinstance(raw,bytes) or not 1<=len(raw)<=MAX_COMMIT_BYTES
            or not raw.startswith(b"tree "+tree.encode("ascii")+b"\n")
            or hashlib.sha1(b"commit "+str(len(raw)).encode("ascii")+b"\0"+raw,
                            usedforsecurity=False).hexdigest()!=candidate):
        raise ValueError("Exact bounded commit evidence required")
    require_clear(raw)
    return raw


def index_evidence(project, candidate, *, include_commit=False):
    """Controller-created index input; never copy a checkout's Git metadata."""
    if type(include_commit) is not bool:raise ValueError("Explicit commit evidence policy required")
    if not SHA.fullmatch(candidate) or not local_objects(project,[candidate]):
        raise ValueError("Exact local index candidate required")
    entries,_=tree_entries(project,candidate)
    tree=git_read(project,["rev-parse","--verify",candidate+"^{tree}"]).decode("ascii").strip()
    if not SHA.fullmatch(tree):raise ValueError("Exact candidate tree required")
    evidence={"candidate":candidate,"tree":tree,"entries":[[str(path),mode,oid] for path,mode,oid in entries]}
    if include_commit:
        size=git_read(project,["cat-file","-s",candidate]).strip()
        if not size.isdigit() or not 1<=int(size)<=MAX_COMMIT_BYTES:
            raise ValueError("Commit evidence exceeds bounded size")
        raw=git_read(project,["cat-file","commit",candidate])
        if len(raw)!=int(size):raise ValueError("Commit evidence size changed")
        evidence["commit"]=validate_commit_evidence(raw,candidate,tree)
    return evidence


def validate_history_limits(value):
    if not isinstance(value,dict) or set(value)!=set(HISTORY_LIMITS):
        raise ValueError("Complete history requires explicit object, pack and unpacked limits")
    for key,maximum in HISTORY_LIMITS.items():integer(value[key],1,maximum,key)
    return dict(value)


def pack_header(count):
    return b"PACK"+(2).to_bytes(4,"big")+count.to_bytes(4,"big")


def history_evidence(project, candidate, destination, limits):
    """Pack exactly the candidate's complete reachable objects; never copy .git.

    History is deliberately not credential-screened here: finding old secrets is
    the consuming check's job. It crosses only into the no-network container.
    """
    # Imported here because correction's evidence owner also imports the runner.
    from .correction import _git,_inventory
    limits=validate_history_limits(limits)
    if not SHA.fullmatch(candidate) or not local_objects(project,[candidate]):
        raise ValueError("Exact local history candidate required")
    # Refuses shallow, grafted, borrowed, partial and index-only repositories.
    inventory,request=_inventory(project.path,candidate,limits["max_unpacked_mb"]*1024*1024,
                                 max_objects=limits["max_objects"])
    maximum=limits["max_pack_mb"]*1024*1024
    # Undeltified zlib output is at most slightly larger than its input.
    estimate=inventory["unpacked_bytes"]+inventory["unpacked_bytes"]//1000+64*inventory["count"]+32
    storage_preflight(destination.parent,required_bytes=min(maximum,estimate),allocation_units=1)
    fd=os.open(destination,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w+b") as pack:
        size=_git(project.path,"pack-objects","--stdout","--no-reuse-delta","--no-reuse-object",
                  "--window=0","--threads=1",data=request,output=pack,limit=maximum)
        pack.flush();pack.seek(0)
        if pack.read(12)!=pack_header(inventory["count"]):
            raise ValueError("History pack differs from the reachable inventory")
        pack.seek(-20,os.SEEK_END);checksum=pack.read(20).hex()
        pack.seek(0);sha256=hashlib.file_digest(pack,"sha256").hexdigest()
    return {"path":destination,"objects":inventory["count"],"unpacked_bytes":inventory["unpacked_bytes"],
            "inventory_digest":inventory["digest"],"pack_bytes":size,"pack_sha256":sha256,"pack_checksum":checksum}
