"""Explicit, read-only pre-merge evidence. No approval, merge, or CI trigger.

GitHub account IDs establish account provenance, not human independence or
substantive review. All owner and workflow-applicability decisions remain manual.
"""
from __future__ import annotations

import subprocess
import time
from .github import SHA
from .local_validation import digest, validate_plan, run_local
from .remote_policy import api_get, inspect
from .review_evidence import read_pr, check_status
from .validation_queue import compact

REPO_JQ="{id,full_name,allow_merge_commit}"
PR_JQ="{number,state,draft,mergeable,author_id:.user.id,head:.head.sha,base:.base.sha,base_ref:.base.ref,head_repo_id:.head.repo.id,base_repo_id:.base.repo.id}"
REVIEWS_JQ="[.[] | {id,user_id:.user.id,state,commit_id}]"
DECISIONS={"APPROVED","CHANGES_REQUESTED","DISMISSED"}
MANUAL_DECISIONS=["Separate reviewer/author credential control and substantive exact-diff review",
                  "Owner authorization, risk, behavior equivalence and release scope",
                  "Actual workflow/job/path applicability and all remaining merge rules",
                  "Fresh base, head, candidate and merge method immediately before any authorized merge"]


def account_id(value):
    return type(value) is int and value>0


def private_policy(raw,project):
    keys={"schema","repository","repository_id","base","author_ids","reviewer_ids"}
    if (not isinstance(raw,dict) or set(raw)!=keys or type(raw["schema"]) is not int
            or raw["schema"]!=1 or not project.repository or "reviewer" not in project.roles
            or raw["repository"]!=project.repository or raw["base"]!=project.base
            or not account_id(raw["repository_id"])):
        raise ValueError("Private merge-readiness policy must match configured repository and base")
    for key in ("author_ids","reviewer_ids"):
        ids=raw[key]
        if (not isinstance(ids,list) or not 1<=len(ids)<=100 or not all(account_id(i) for i in ids)
                or len(set(ids))!=len(ids)):
            raise ValueError("Expected bounded distinct positive GitHub account IDs")
    if set(raw["author_ids"]) & set(raw["reviewer_ids"]):
        raise ValueError("Author and reviewer account allowlists must be disjoint")
    return raw


def remote_identity(project,number,reader):
    # GitHub documents chronological review ordering. Reject a full page rather
    # than risk overlooking a later review or a changes-requested decision.
    repo=reader(project,"",REPO_JQ)
    pr=reader(project,f"pulls/{number}",PR_JQ)
    reviews=reader(project,f"pulls/{number}/reviews?per_page=100",REVIEWS_JQ)
    if (not isinstance(repo,dict) or not isinstance(pr,dict) or not isinstance(reviews,list)
            or len(reviews)>=100):
        raise ValueError("Complete bounded repository, PR and review evidence required")
    seen=set()
    for review in reviews:
        if (not isinstance(review,dict) or not account_id(review.get("id")) or review["id"] in seen
                or not account_id(review.get("user_id"))
                or review.get("state") not in DECISIONS|{"COMMENTED","PENDING"}
                or (review["state"] in DECISIONS and
                    (not isinstance(review.get("commit_id"),str) or not SHA.fullmatch(review["commit_id"])))):
            raise ValueError("Unverifiable GitHub review history")
        seen.add(review["id"])
    return repo,pr,reviews


def identity_blockers(identity,policy,pr,number):
    repo,meta,reviews=identity
    blockers=[]
    author=meta.get("author_id")
    rid=policy["repository_id"]
    if (not all(account_id(i) for i in (repo.get("id"),meta.get("head_repo_id"),meta.get("base_repo_id")))
            or repo.get("id")!=rid or repo.get("full_name")!=policy["repository"]
            or meta.get("head_repo_id")!=rid or meta.get("base_repo_id")!=rid):
        blockers.append("Repository identity mismatch or cross-repository PR")
    if (meta.get("number")!=number or meta.get("state")!="open" or meta.get("draft") is not False
            or meta.get("mergeable") is not True or meta.get("base_ref")!=policy["base"]
            or meta.get("base")!=pr["baseRefOid"] or meta.get("head")!=pr["headRefOid"]):
        blockers.append("REST PR identity, revisions or mergeability not confirmed")
    if not account_id(author) or author not in policy["author_ids"]:
        blockers.append("PR author account not allowlisted")
    if repo.get("allow_merge_commit") is not True:
        blockers.append("Merge-commit method not explicitly available; squash/rebase not assessed")
    latest={}
    for review in reviews:
        if review["state"] in DECISIONS:
            latest[review["user_id"]]=review
    # A comment alone does not cancel a previous substantive decision.
    if any(r["state"]=="CHANGES_REQUESTED" for r in latest.values()):
        blockers.append("Unresolved changes-requested review")
    approved=[{"review_id":r["id"],"account_id":uid,"head":r["commit_id"]}
              for uid,r in latest.items() if uid!=author and uid in policy["reviewer_ids"]
              and r["state"]=="APPROVED" and r["commit_id"]==pr["headRefOid"]]
    if not approved:
        blockers.append("No current exact-head approval from an allowlisted non-author account")
    return blockers,approved


def assess(project,state,plan,policy,number,*,reader=api_get,pr_reader=read_pr,
           remote_reader=inspect,evidence_reader=run_local,now=time.time):
    plan=validate_plan(plan,project)
    policy=private_policy(policy,project)
    if type(number) is not int or number<1:raise ValueError("Positive PR number required")
    pr=pr_reader(project,number)
    candidate=(pr.get("potentialMergeCommit") or {}).get("oid")
    result={"repository":project.repository,"pr":number,"head":pr["headRefOid"],"base":pr["baseRefOid"],
            "candidate":candidate,"planned_merge_method":"merge","policy_digest":digest(policy),
            "validation_plan_digest":digest(plan),"status":"blocked","merge_authorized":False,
            "manual_decisions":MANUAL_DECISIONS.copy(),"blockers":[],"observed_at":now()}
    b=result["blockers"]
    if (pr["state"]!="OPEN" or pr["baseRefName"]!=project.base or pr["isDraft"]
            or pr.get("mergeable")!="MERGEABLE" or pr.get("mergeStateStatus")!="CLEAN"
            or pr.get("reviewDecision") in ("CHANGES_REQUESTED","REVIEW_REQUIRED")
            or not isinstance(candidate,str) or not SHA.fullmatch(candidate)):
        b.append("Open ready PR with clean mergeability, current candidate and no outstanding review requirement needed")
        return result
    rollup=pr.get("statusCheckRollup")
    if rollup is None or any(check_status(c) not in ("passed","skipped","neutral") for c in rollup):
        b.append("PR check rollup unavailable or contains pending, failed, cancelled or unknown checks")
        return result
    # Skipped and neutral results still require manual applicability verification.
    # Don't query further when configured local proof is unavailable.
    if not plan["enabled"] or not plan["isolated_host_acknowledged"]:
        b.append("Local validation plan or isolated host approval disabled")
        return result
    try:
        local=compact(evidence_reader(project,state,plan,candidate,pr["baseRefOid"],
                                      evidence_only=True,execute=False,targeted=False),
                      plan,project,candidate,pr["baseRefOid"],evidence_only=True)
    except (ValueError,OSError,RuntimeError,KeyError,subprocess.TimeoutExpired):
        b.append("Exact test-merge candidate local evidence unavailable")
        return result
    result["local_validation"]=local
    if local["status"]!="full_passed" or local["includes_supplied_base"] is not True:
        b.append("Current full local validation of the exact test-merge candidate required")
        return result
    identity=remote_identity(project,number,reader)
    reasons,approvals=identity_blockers(identity,policy,pr,number)
    b.extend(reasons)
    if b:return result
    remote=remote_reader(project,number,candidate_kind="merge",reader=reader,pr_reader=pr_reader,now=now)
    result["named_status_check_evidence"]=remote.get("named_status_check_evidence","unknown")
    if (remote.get("repository")!=project.repository or remote.get("pr")!=number
            or remote.get("head")!=pr["headRefOid"] or remote.get("base")!=pr["baseRefOid"]
            or remote.get("candidate")!=candidate or remote.get("candidate_kind")!="merge"
            or remote.get("status")!="review_only" or remote.get("test_merge_parents_verified") is not True
            or remote.get("merge_authorized") is not False
            or remote.get("named_status_check_evidence") not in ("observed_named_checks_passed","no_requirements_observed")):
        b.append("Exact remote merge candidate or required named-check evidence incomplete")
        return result
    # Catch changed review decisions, repo method, or PR during remote inspection.
    if remote_identity(project,number,reader)!=identity or pr_reader(project,number)!=pr:
        b.append("PR, repository or reviews changed during evidence collection")
        return result
    verified_at=now()
    if any(not 0<=verified_at-c["finished_at"]<=plan["cache_hours"]*3600 for c in local["checks"]):
        b.append("Local validation receipt expired during inspection")
        return result
    result["remote_evidence_digest"]=digest({k:v for k,v in remote.items() if k not in ("observed_at","verified_at")})
    result["review_history_digest"]=digest(identity[2])
    result["github_account_approvals"]=approvals
    result["github_author_account_id"]=identity[1]["author_id"]
    result["verified_at"]=verified_at
    result["status"]="manual_review_required"
    # Digest is correlation only, not a reusable authorization token.
    result["evidence_digest"]=digest({k:v for k,v in result.items() if k not in ("observed_at","verified_at")})
    return result
