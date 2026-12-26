"""Read-only, exact-PR handoff of already-recorded local validation evidence.

No test execution, merge, approval, status publication, or remote CI trigger.
"""
from __future__ import annotations
from collections import Counter
import json
import subprocess
import time

from .config import REPO
from .github import SHA, gh_json
from .issues import remote_base
from .local_validation import run_local, required_checks, validate_plan, digest

FIELDS="number,state,headRefOid,baseRefName,baseRefOid,isDraft,mergeable,reviewDecision,mergeStateStatus,statusCheckRollup,potentialMergeCommit"


def check_status(check):
    if not isinstance(check,dict):raise ValueError("Invalid reported check evidence")
    state=check.get("state")
    if state is not None:
        if not isinstance(state,str):return "unknown"
        return {"SUCCESS":"passed","PENDING":"pending","EXPECTED":"pending",
                "FAILURE":"failed","ERROR":"failed"}.get(state,"unknown")
    status,conclusion=check.get("status"),check.get("conclusion")
    if not isinstance(status,str) or (conclusion is not None and not isinstance(conclusion,str)):return "unknown"
    if status in ("QUEUED","IN_PROGRESS","WAITING","PENDING","REQUESTED"):return "pending"
    if status!="COMPLETED":return "unknown"
    return {"SUCCESS":"passed","FAILURE":"failed","TIMED_OUT":"failed","ACTION_REQUIRED":"failed",
            "STARTUP_FAILURE":"failed","STALE":"unknown","CANCELLED":"cancelled",
            "SKIPPED":"skipped","NEUTRAL":"neutral"}.get(conclusion,"unknown")


def read_pr(project, number):
    if not project.repository or not REPO.fullmatch(project.repository) or "reviewer" not in project.roles:
        raise ValueError("Allowlisted GitHub project and reviewer role required")
    if type(number) is not int or number<1:raise ValueError("Positive PR number required")
    raw=gh_json(["pr","view",str(number),"--repo","github.com/"+project.repository,"--json",FIELDS])
    if (not isinstance(raw,dict) or type(raw.get("number")) is not int or raw["number"]!=number or
            not all(isinstance(raw.get(k),str) and SHA.fullmatch(raw[k]) for k in ("headRefOid","baseRefOid")) or
            not isinstance(raw.get("baseRefName"),str) or type(raw.get("isDraft")) is not bool or
            raw.get("state") not in ("OPEN","CLOSED","MERGED") or
            (raw.get("statusCheckRollup") is not None and not isinstance(raw["statusCheckRollup"],list))):
        raise ValueError("Incomplete or unexpected exact PR evidence")
    checks=raw.get("statusCheckRollup")
    if checks is not None and len(checks)>250:raise ValueError("Reported check rollup exceeds review bound")
    # Normalize ordering only. Preserve absence separately from an observed empty list.
    normalized=sorted(checks,key=lambda c:json.dumps(c,sort_keys=True)) if checks is not None else None
    for check in normalized or []:check_status(check)
    merge=raw.get("potentialMergeCommit")
    candidate={"oid":merge.get("oid")} if isinstance(merge,dict) else None
    return {**{k:raw.get(k) for k in FIELDS.split(",") if k not in ("statusCheckRollup","potentialMergeCommit")},
            "statusCheckRollup":normalized,"potentialMergeCommit":candidate}


def assess(project, state, plan, number, *, reader=read_pr, base_reader=remote_base,
           evidence_reader=run_local, now=time.time):
    plan=validate_plan(plan,project)
    pr=reader(project,number)
    report={"repository":project.repository,"pr":number,"head":pr["headRefOid"],
            "base":pr["baseRefOid"],"base_branch":pr["baseRefName"],
            "observed_at":now(),"draft":pr["isDraft"],"state":pr["state"],
            "mergeable":pr.get("mergeable"),"merge_state":pr.get("mergeStateStatus"),
            "review_decision":pr.get("reviewDecision"),
            "reported_check_rollup_available":pr["statusCheckRollup"] is not None,
            "reported_check_counts":dict(Counter(check_status(c) for c in (pr["statusCheckRollup"] or []))),
            "required_remote_checks":"not_verified","merge_authorized":False,
            "verdict":"review_only","local_evidence_current":False,
            "head_includes_current_base":None,"blockers":[]}
    if pr["state"]!="OPEN" or pr["baseRefName"]!=project.base:
        report["verdict"]="not_eligible"
        report["blockers"].append("PR is closed, merged, or targets a different branch")
        return report
    current=base_reader(project)
    if not isinstance(current,str) or not SHA.fullmatch(current):raise ValueError("Current remote target SHA unavailable")
    report["current_base"]=current
    if current!=pr["baseRefOid"]:
        report["verdict"]="stale"
        report["blockers"].append("PR base evidence does not match current remote target")
        return report
    # Use only a full-plan exact head/base lookup. No targeted result can satisfy this handoff.
    try:
        local=evidence_reader(project,state,plan,pr["headRefOid"],current,evidence_only=True,execute=False,targeted=False)
    except (ValueError,OSError,RuntimeError,KeyError,subprocess.TimeoutExpired) as error:
        # Never print repository or engine process output, and never retry unavailable evidence.
        local={"status":"unavailable","reason":type(error).__name__}
    # Re-read both objects: neither a status transition nor a base change is silently accepted.
    later=reader(project,number);later_base=base_reader(project)
    if later!=pr or later_base!=current:
        report["verdict"]="stale"
        report["blockers"].append("PR or target changed during local evidence inspection")
        report["local_validation"]={"status":"stale"}
        return report
    report["local_validation"]=local
    current_full=(local.get("status")=="full_passed" and local.get("mode")=="full"
                  and local.get("candidate")==pr["headRefOid"] and local.get("base")==current
                  and local.get("project")==project.name and local.get("evidence_only") is True
                  and local.get("plan_digest")==digest(plan)
                  and isinstance(local.get("checks"),list)
                  and len(local["checks"])==len(required_checks(plan))
                  and all(isinstance(c,dict) and c.get("status")=="passed" and c.get("cached") is True
                          and c.get("name")==definition["name"] for c,definition in zip(local["checks"],required_checks(plan))))
    report["local_evidence_current"]=current_full
    if (local.get("candidate")==pr["headRefOid"] and local.get("base")==current and local.get("project")==project.name
            and type(local.get("includes_supplied_base")) is bool):
        report["head_includes_current_base"]=local["includes_supplied_base"]
    report["verified_at"]=now()
    if not current_full:report["blockers"].append("Current full-plan local validation evidence unavailable or incomplete")
    elif not report["head_includes_current_base"]:report["blockers"].append("Tested PR head does not contain the supplied current base")
    if pr["isDraft"]:report["blockers"].append("PR remains a draft")
    if pr.get("mergeable")!="MERGEABLE":report["blockers"].append("Mergeability is conflicting or unverified")
    if pr.get("mergeStateStatus")!="CLEAN":report["blockers"].append("GitHub does not report a clean merge state")
    if pr.get("reviewDecision")=="CHANGES_REQUESTED":report["blockers"].append("Changes requested")
    if pr.get("reviewDecision")=="REVIEW_REQUIRED":report["blockers"].append("GitHub reports review required")
    if not report["reported_check_rollup_available"]:
        report["blockers"].append("Reported check rollup unavailable")
    if any(k in report["reported_check_counts"] for k in ("pending","failed","cancelled","skipped","neutral","unknown")):
        report["blockers"].append("One or more reported checks are non-passing or ambiguous; applicability requires independent verification")
    report["blockers"].append("Actual required remote checks, substantive source review, ownership and merge authorization are not verified by this handoff")
    return report
