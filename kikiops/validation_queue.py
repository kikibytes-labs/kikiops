"""Owner-approved local validation work and privacy-preserving reviewer evidence."""
from __future__ import annotations
from dataclasses import replace
from pathlib import Path
import json
import math
import re
import subprocess

from .local_validation import private_plan_file, required_checks, validate_plan, run_local, digest
from .github import SHA
from .proposal import check_scope
from .store import Queue

DIGEST=re.compile(r"^[a-f0-9]{64}$")
LOCAL_STATUSES={"full_passed","targeted_passed","incomplete"}
CHECK_STATUSES={"passed","failed","blocked","timeout","interrupted","running","not_run","no_current_pass"}


def project_plan(config,project):
    path=project.validation_plan
    if path is None:raise ValueError("Project has no owner-configured validation plan")
    resolved=path.resolve()
    if any(p.path==resolved or p.path in resolved.parents for p in config.projects.values()):
        raise ValueError("Validation plan must stay outside all managed repositories")
    return validate_plan(private_plan_file(path,project,config.state),project)


def compact(report,plan,project,head,base,*,evidence_only):
    """Accept only exact evidence and bounded metadata; never return raw output or argv."""
    if (not isinstance(report,dict) or report.get("project")!=project.name or report.get("candidate")!=head
            or report.get("base")!=base or report.get("plan_digest")!=digest(plan)
            or report.get("status") not in LOCAL_STATUSES or report.get("mode") not in ("full","targeted")
            or report.get("evidence_only") is not evidence_only
            or report.get("merge_authorized") is not False or report.get("github_checks_verified") is not False
            or type(report.get("includes_supplied_base")) is not bool
            or not isinstance(report.get("environment_digest"),str) or not DIGEST.fullmatch(report["environment_digest"])):
        raise ValueError("Local report does not match exact approved plan/candidate")
    checks=report.get("checks")
    if not isinstance(checks,list) or not checks or len(checks)>len(plan["checks"]):
        raise ValueError("Local report missing bounded check results")
    expected=[c["name"] for c in plan["checks"]]
    names=[];safe=[]
    for check in checks:
        if not isinstance(check,dict) or check.get("name") not in expected or check["name"] in names:
            raise ValueError("Unexpected or duplicate local check result")
        if check.get("status") not in CHECK_STATUSES or type(check.get("cached")) is not bool:
            raise ValueError("Invalid local check result")
        names.append(check["name"])
        item={k:check[k] for k in ("name","status","cached")}
        receipt=check.get("receipt")
        if receipt is not None:
            if not isinstance(receipt,str) or not DIGEST.fullmatch(receipt):raise ValueError("Invalid local receipt identity")
            item["receipt"]=receipt
        when=check.get("finished_at")
        if when is not None:
            if type(when) not in (float,int) or not math.isfinite(when):raise ValueError("Invalid local receipt timestamp")
            item["finished_at"]=when
        if check["status"]=="passed" and (receipt is None or when is None or (evidence_only and not check["cached"])):
            raise ValueError("Pass requires matching observed receipt")
        safe.append(item)
    required={c["name"] for c in required_checks(plan)}
    if report["mode"]=="full" and names!=[name for name in expected if name in required or name in names]:
        raise ValueError("Full validation does not contain all configured checks")
    all_passed=all(c["status"]=="passed" for c in safe)
    if (report["status"]=="full_passed" and (report["mode"]!="full" or not all_passed)) or (
            report["status"]=="targeted_passed" and (report["mode"]!="targeted" or not all_passed)):
        raise ValueError("Local pass inconsistent with check evidence")
    return {k:report[k] for k in ("project","candidate","base","plan_digest","environment_digest","mode",
                                  "status","includes_supplied_base","evidence_only","merge_authorized","github_checks_verified")} | {"checks":safe}


def project_binding(project):
    return digest({"project":project.name,"repository":project.repository,
                   "checkout":str(project.path.resolve()),"target":project.base})


def enqueue_validation(queue,config,project_name,candidate,base,approved_digest,*,targeted=False,
                       review_task=None,priority="P1",checks=None):
    if not config.local_validation_queue_enabled:
        raise ValueError("Queued local execution disabled")
    project=config.projects.get(project_name)
    if not project or "reviewer" not in project.roles:
        raise ValueError("Allowlisted reviewer project required")
    plan=project_plan(config,project)
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Explicit validation plan and isolated host approval required")
    named={} if checks is None else {"checks":checks}
    preview=run_local(project,config.state,plan,candidate,base,targeted=targeted,**named)
    if not isinstance(approved_digest,str) or approved_digest!=preview["plan_digest"]:
        raise ValueError("Approve the exact private plan digest from a fresh preview")
    payload={"kind":"local_validation","candidate":candidate,"base":base,"plan_digest":approved_digest,
             "targeted":targeted,"review_task":review_task,"retry_failed":False,"project_binding":project_binding(project),**named}
    if review_task is not None:
        if type(review_task) is not int or review_task<1:
            raise ValueError("Invalid linked review task")
        row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(review_task,)).fetchone()
        if not row or row["project"]!=project_name or row["role"]!="reviewer" or row["status"] not in ("ready","running","waiting_ci"):
            raise ValueError("Linked review is not an eligible existing PR review")
        pr=json.loads(row["payload"])
        if (pr.get("kind")!="pr" or pr.get("repository")!=project.repository or
                pr.get("evidence",{}).get("headRefOid")!=candidate or
                pr.get("evidence",{}).get("baseRefOid")!=base or
                pr.get("evidence",{}).get("baseRefName")!=project.base):
            raise ValueError("Linked review must match exact approved PR candidate/base")
    key="local-validation:"+digest(payload)
    return queue.enqueue(project_name,"reviewer",key,priority,"Local validation of "+candidate[:12],payload)


def correction_checks(plan,defect,*,full=False):
    """The checks one fix must pass before its pull request, or in full on its merge candidate. None means the usual full run.

    A repair of the base always runs the checks it repairs, even nightly ones.
    """
    from .defects import repaired_checks
    required={c["name"] for c in required_checks(plan)}
    wanted=(required if full else set(plan.get("quick_checks",required)))|set(repaired_checks(defect))
    return None if wanted==required else [c["name"] for c in plan["checks"] if c["name"] in wanted]


def _correction_context(queue,config,project_name,author_task,regression_paths,preparation_digest,
                        *,variant,max_object_mb):
    # Imported here because correction's evidence owner also imports the runner.
    from .correction import inspect_candidates
    if variant not in ("regression","correction"):
        raise ValueError("Choose the regression or correction candidate")
    project=config.projects.get(project_name)
    if not project or "reviewer" not in project.roles:
        raise ValueError("Allowlisted reviewer project required")
    regression_paths=check_scope(regression_paths) if regression_paths else []
    receipt=inspect_candidates(queue,config,project,author_task,regression_paths,preparation_digest,
                               max_object_mb=max_object_mb)
    plan=project_plan(config,project)
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Explicit validation plan and isolated host approval required")
    author=queue.db.execute("SELECT payload FROM tasks WHERE id=?",(author_task,)).fetchone()
    checks=correction_checks(plan,json.loads(author["payload"])["defect"])
    binding={"author_task":author_task,"regression_paths":regression_paths,"preparation_digest":preparation_digest,
             "variant":variant,"max_object_mb":max_object_mb}
    payload={"kind":"local_validation","candidate":receipt[variant+"_candidate"],"base":receipt["base"],
             "plan_digest":digest(plan),"targeted":variant=="regression","review_task":None,"retry_failed":False,
             "project_binding":project_binding(project),"correction":binding,
             **({"checks":checks} if checks else {})}
    return replace(project,path=Path(receipt["path"])),plan,payload


def preview_correction_validation(queue,config,project_name,author_task,regression_paths,preparation_digest,
                                  *,variant,max_object_mb=1024):
    """Plan validation of a verified existing candidate; create no task or objects."""
    project,plan,payload=_correction_context(queue,config,project_name,author_task,regression_paths,preparation_digest,
                                           variant=variant,max_object_mb=max_object_mb)
    return run_local(project,config.state,plan,payload["candidate"],payload["base"],targeted=payload["targeted"],checks=payload.get("checks"))


def enqueue_correction_validation(queue,config,project_name,author_task,regression_paths,preparation_digest,
                                  approved_plan_digest,*,variant="correction",max_object_mb=1024,priority="P1"):
    if not config.local_validation_queue_enabled:raise ValueError("Queued local execution disabled")
    project,plan,payload=_correction_context(queue,config,project_name,author_task,regression_paths,preparation_digest,
                                           variant=variant,max_object_mb=max_object_mb)
    preview=run_local(project,config.state,plan,payload["candidate"],payload["base"],targeted=payload["targeted"])
    if not isinstance(approved_plan_digest,str) or approved_plan_digest!=preview["plan_digest"]:
        raise ValueError("Approve the exact private plan digest from a fresh preview")
    return queue.enqueue(project_name,"reviewer","local-validation:"+digest(payload),priority,
                         "Local validation of "+payload["candidate"][:12],payload)


def admitted(payload):
    """The payload as it was first queued. A retry only changes which earlier results may be reused."""
    return {**{key:value for key,value in payload.items() if key!="fresh"},"retry_failed":False}


def execute_queued(task,config,*,local=run_local):
    if not config.local_validation_queue_enabled:
        raise ValueError("Queued local execution disabled")
    project=config.projects.get(task["project"])
    if not project or task["role"]!="reviewer" or "reviewer" not in project.roles:
        raise ValueError("Local validation project/role not allowlisted")
    payload=json.loads(task["payload"])
    fields={"kind","candidate","base","plan_digest","targeted","review_task","retry_failed","project_binding"}
    if (not isinstance(payload,dict) or payload.get("fresh",True) is not True
            or set(payload)-{"fresh"} not in (fields,fields|{"correction"},fields|{"checks"},fields|{"correction","checks"})
            or payload["kind"]!="local_validation" or type(payload["targeted"]) is not bool
            or type(payload["retry_failed"]) is not bool
            or not isinstance(payload["candidate"],str) or not SHA.fullmatch(payload["candidate"])
            or (payload["base"] is not None and (not isinstance(payload["base"],str) or not SHA.fullmatch(payload["base"])))
            or (payload["review_task"] is not None and (type(payload["review_task"]) is not int or payload["review_task"]<1))):
        raise ValueError("Invalid owner-queued validation payload")
    if project_binding(project)!=payload["project_binding"]:
        raise ValueError("Approved local repository/checkout binding changed; queue fresh approval")
    if "correction" in payload:
        binding=payload["correction"]
        if (not isinstance(binding,dict) or set(binding)!={"author_task","regression_paths","preparation_digest","variant","max_object_mb"}
                or not (config.state/"queue.sqlite").is_file()):
            raise ValueError("Invalid queued correction binding")
        queue=Queue(config.state)
        try:
            row=queue.db.execute("SELECT * FROM tasks WHERE id=?",(task["id"],)).fetchone()
            if (not row or row["status"]!="running" or row["project"]!=task["project"] or row["role"]!=task["role"]
                    or json.loads(row["payload"])!=payload
                    or row["dedupe"]!="local-validation:"+digest(admitted(payload))):
                raise ValueError("Queued correction task changed or is not claimed")
            project,plan,expected=_correction_context(queue,config,task["project"],**binding)
            if admitted(payload)!=expected:raise ValueError("Approved correction candidate binding changed")
        finally:queue.close()
    else:
        plan=project_plan(config,project)
    if digest(plan)!=payload["plan_digest"]:
        raise ValueError("Approved private validation plan changed; queue fresh approval")
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        raise ValueError("Validation plan or host approval revoked")
    report=local(project,config.state,plan,payload["candidate"],payload["base"],
                 targeted=payload["targeted"],execute=True,retry_failed=payload["retry_failed"],
                 **{key:payload[key] for key in ("checks","fresh") if key in payload})
    return compact(report,plan,project,payload["candidate"],payload["base"],evidence_only=False)


def reviewer_evidence(config,project,head,base,*,local=run_local):
    if project.validation_plan is None:
        return {"status":"not_configured","merge_authorized":False,"github_checks_verified":False}
    try:
        plan=project_plan(config,project)
        if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
            return {"status":"not_enabled","merge_authorized":False,"github_checks_verified":False}
        report=local(project,config.state,plan,head,base,execute=False,evidence_only=True,targeted=False)
        return compact(report,plan,project,head,base,evidence_only=True)
    except (OSError,ValueError,RuntimeError,KeyError,subprocess.TimeoutExpired):
        return {"status":"unavailable","merge_authorized":False,"github_checks_verified":False}
