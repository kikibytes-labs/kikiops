"""Explicit owner-evidenced defect proposal lane; never grants publish authority."""
from __future__ import annotations
import hashlib
import json
import time
from pathlib import Path
from .config import integer,read_private,ROLES
from .github import SHA
from .privacy import findings
from .proposal import check_scope,digest,read_scoped

FIELDS={"evidence_type","expected","observed","contract_basis","reproduction","regression_validation"}

def evidence(raw):
    if (not isinstance(raw,dict) or set(raw)!=FIELDS
            or raw["evidence_type"] not in ("reproduced","contract_trace","failing_checks")):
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

def repaired_checks(defect):
    """Names of the checks this work repairs because the base itself fails them. Only the controller files such work."""
    if not isinstance(defect,dict) or defect["evidence"]["evidence_type"]!="failing_checks":return []
    # The finding's tag comes first, as in every field.
    names=json.loads(defect["evidence"]["regression_validation"].split(" ",1)[1])
    if not isinstance(names,list) or not names or any(not isinstance(name,str) for name in names):raise ValueError("Named failing checks required")
    return names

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
    if raw.get("evidence_type")=="failing_checks":raise ValueError("Only KikiOps files repairs of failing checks")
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


def finding_plan(queue,config,project_name,source_task,finding,*,role,title,paths,regression_paths,head,context,
                 severity="P2",max_object_mb=1024):
    """Bind one recorded finding to an operator-chosen correction scope; queue nothing.

    The finding identifies what is being corrected. Its text never supplies the
    scope, role, evidence, title or any permission: those come from the operator.
    """
    # Imported here because these owners also import this module.
    from .correction import _base,_git
    from .integration import execution
    from .publisher import canonical
    from .runner import validate
    from .validation_queue import project_binding,project_plan
    from .store import SEVERITY
    integer(source_task,1,2**63-1,"source_task");integer(finding,1,1000,"finding");integer(max_object_mb,1,3072,"max_object_mb")
    project=config.projects.get(project_name)
    if (not project or project.defect_policy!="evidence_backed_proposals" or "reviewer" not in project.roles
            or role=="reviewer" or role not in project.roles or not config.live_proposals
            or not config.local_validation_queue_enabled or config.state.resolve()!=queue.state.resolve()):
        raise ValueError("Explicit correction policy, live proposals, local validation and separate roles required")
    if severity not in SEVERITY:raise ValueError("Invalid correction priority")
    if (not isinstance(title,str) or not title.strip() or len(title)>200 or not title.isprintable()
            or findings(title.encode())):
        raise ValueError("Bounded single-line operator title without credentials required")
    source,run=execution(queue,source_task)
    report=validate(json.loads(source["result"]))
    payload=json.loads(source["payload"])
    if source["project"]!=project_name or payload.get("kind") not in ("manual","pr","issue"):
        raise ValueError("Completed analysis finding from this project required")
    if report["risk"] not in ("LOW","MEDIUM"):
        raise ValueError("High or unknown risk finding requires a separate owner decision")
    if finding>len(report["findings"]):raise ValueError("Recorded finding not found")
    text=report["findings"][finding-1];encoded=text.encode()
    if not text.strip() or len(encoded)>8000 or findings(encoded):
        raise ValueError("Bounded nonempty finding without credential patterns required")
    paths=check_scope(paths);regression_paths=check_scope(regression_paths)
    if not set(regression_paths)<set(paths):raise ValueError("Separate regression and correction scopes required")
    if _base(project)!=head:raise ValueError("Exact current local base required")
    for value in read_scoped(project,head,paths,_git).values():
        if findings(value.encode()):raise ValueError("Scoped source requires credential review before correction")
    plan=project_plan(config,project)
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Explicit local validation plan and isolated host required")
    value={"schema":1,"controller_id":queue.control("controller_id"),"project":project_name,
           "project_binding":project_binding(project),
           "source":{"task":source_task,"execution":run["id"],"result_digest":run["result_digest"],"finding":finding,
                     "finding_digest":hashlib.sha256(encoded).hexdigest(),"risk":report["risk"]},
           "role":role,"title":title,"severity":severity,"head":head,"paths":paths,"regression_paths":regression_paths,
           "defect_approval":approval(project_name,role,head,paths,context)["approval_sha256"],
           "max_object_mb":max_object_mb,"validation_plan_digest":digest(canonical(plan))}
    return {"plan":value,"plan_digest":digest(canonical(value)),"finding_text":text,
            "analyzed_head":payload["evidence"]["headRefOid"] if payload["kind"]=="pr" else payload.get("head"),"existing_corrections":finding_corrections(queue,project_name,value),
            "publication_authorized":False}


def finding_corrections(queue,project_name,plan):
    """Every correction already approved for this finding text, whichever audit reported it."""
    return [dict(row) for row in queue.db.execute(
        "SELECT f.author_task,f.source_task,f.head,t.status AS author_status,c.status AS continuation_status "
        "FROM finding_corrections f JOIN tasks t ON t.id=f.author_task "
        "LEFT JOIN correction_continuations c ON c.author_task=f.author_task "
        "WHERE t.project=? AND f.finding_digest=? ORDER BY f.author_task",
        (project_name,plan["source"]["finding_digest"]))]


def enroll_finding(queue,config,approved_digest,project_name,source_task,finding,**scope):
    """Atomically queue one approved correction with its local validation continuation."""
    from .correction import _admit_continuation,continuation_plan
    with queue.transaction():
        # Recomputed from current source, policy and base under the write lock.
        current=finding_plan(queue,config,project_name,source_task,finding,**scope);plan=current["plan"]
        if not isinstance(approved_digest,str) or approved_digest!=current["plan_digest"]:
            raise ValueError("Exact finding correction digest approval required")
        identity=(source_task,plan["source"]["finding_digest"],plan["head"])
        exact=queue.db.execute("SELECT approval,author_task FROM finding_corrections WHERE source_task=? "
                               "AND finding_digest=? AND head=?",identity).fetchone()
        if exact:
            if json.loads(exact["approval"])!=plan:raise ValueError("Existing finding approval cannot be replaced")
            return exact["author_task"],False
        # The same finding may be reported by several audits. A base gets one approval;
        # another base needs the earlier correction withdrawn, stale or finished
        # without a patch, which is what a complete defect proposal means.
        for earlier in current["existing_corrections"]:
            if earlier["head"]==plan["head"]:
                raise ValueError("Finding already has a correction on this base")
            if earlier["author_status"] not in ("superseded","complete"):
                raise ValueError("Finding already has a correction; withdraw it before approving another")
        approved=approval(project_name,plan["role"],plan["head"],plan["paths"],scope["context"])
        author,created=queue._enqueue_locked(project_name,plan["role"],"defect-proposal:"+approved["approval_sha256"],
            plan["severity"],plan["title"],{"kind":"defect_proposal","head":plan["head"],"paths":plan["paths"],"defect":approved})
        if not created:raise ValueError("Exact correction was already queued separately")
        continuation=continuation_plan(queue,config,project_name,author,plan["regression_paths"],
                                       max_object_mb=plan["max_object_mb"])["plan"]
        if continuation["validation_plan_digest"]!=plan["validation_plan_digest"]:
            raise ValueError("Approved validation plan changed during enrollment")
        _admit_continuation(queue,continuation)
        queue.db.execute("INSERT INTO finding_corrections VALUES(?,?,?,?,?,?)",
                         (*identity,json.dumps(plan,sort_keys=True),author,time.time()))
        queue.event("finding_enrolled",f"Exact correction approved from task #{source_task} finding {finding}",author)
        return author,True
