"""Explicit owner-evidenced defect proposal lane; never grants publish authority."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from .config import read_private,ROLES
from .github import SHA
from .privacy import findings
from .proposal import check_scope

FIELDS={"evidence_type","expected","observed","contract_basis","reproduction","regression_validation"}

def evidence(raw):
    if (not isinstance(raw,dict) or set(raw)!=FIELDS
            or raw["evidence_type"] not in ("reproduced","contract_trace")):
        raise ValueError("Explicit defect evidence and expected/observed contract required")
    for k in FIELDS-{"evidence_type"}:
        value=raw[k]
        if not isinstance(value,str) or not value.strip() or len(value.encode())>4000:
            raise ValueError("Bounded nonempty defect evidence fields required")
    if raw["expected"].strip()==raw["observed"].strip():
        raise ValueError("Expected and observed behavior must differ")
    if findings(json.dumps(raw,ensure_ascii=False).encode()):
        raise ValueError("Potential credential pattern in defect evidence")
    return dict(raw)

def _unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError("Duplicate defect evidence field")
        result[key]=value
    return result

def load_evidence(path,config):
    path=Path(path).expanduser().absolute()
    resolved=path.resolve()
    roots=[Path(__file__).resolve().parent.parent,config.state.resolve(),*(p.path.resolve() for p in config.projects.values())]
    if (any(resolved==p or p in resolved.parents for p in roots) or
            any((p/".git").exists() or (p/".git").is_symlink() for p in resolved.parents)):
        raise ValueError("Defect evidence file must stay outside all source, managed projects and state")
    try:raw=json.loads(read_private(path,24_000),object_pairs_hook=_unique)
    except (ValueError,UnicodeError,RecursionError):raise ValueError("Invalid private defect evidence file") from None
    return evidence(raw)

def approval(project,role,head,paths,context):
    if role not in ROLES or role=="reviewer" or not isinstance(head,str) or not SHA.fullmatch(head):
        raise ValueError("Exact base and non-reviewer proposal role required")
    paths=check_scope(paths);context=evidence(context)
    material={"format":1,"project":project,"role":role,"head":head,"paths":paths,"evidence":context}
    sha=hashlib.sha256(json.dumps(material,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()
    return {"role":role,"evidence":context,"approval_sha256":sha}

def validate_approval(project,head,paths,approved):
    if not isinstance(approved,dict) or set(approved)!={"role","evidence","approval_sha256"}:
        raise ValueError("Defect proposal approval absent")
    if approval(project,approved["role"],head,paths,approved["evidence"])!=approved:
        raise ValueError("Exact defect proposal approval mismatch")
    return approved
