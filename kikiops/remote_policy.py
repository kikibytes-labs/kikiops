"""Read-only evidence for named remote status-check requirements.

No workflow invocation, permission changes, bypass or merge. Missing policy or
candidate metadata remains unknown, not evidence that checks are optional.
"""
from __future__ import annotations
from urllib.parse import quote
import time

from .config import REPO
from .github import SHA, IntakeError, gh_json
from .review_evidence import read_pr

# Only direct named-check rules can be assessed by this adapter. Other rules
# remain visible, and rules that can impose additional validation are unverified.
NON_CHECK_RULES={"creation","update","deletion","required_linear_history","required_signatures",
                 "pull_request","non_fast_forward","commit_message_pattern","commit_author_email_pattern",
                 "committer_email_pattern","branch_name_pattern","tag_name_pattern"}


def api_get(project, suffix, jq):
    if not project.repository or not REPO.fullmatch(project.repository):
        raise ValueError("Explicit allowlisted GitHub repository required")
    return gh_json(["api","--hostname","github.com","--method","GET",f"repos/{project.repository}" + ("/"+suffix if suffix else ""),"--jq",jq])


def optional(reader,project,suffix,jq):
    try:return reader(project,suffix,jq)
    except IntakeError as error:
        if error.quota:raise
        return None
    except (OSError,ValueError,KeyError):
        return None


def requirement(item, source, app_field):
    if (not isinstance(item,dict) or not isinstance(item.get("context"),str)
            or not item["context"].strip() or len(item["context"])>256):
        raise ValueError("Invalid required-context metadata")
    app=item.get(app_field)
    if app is not None and (type(app) is not int or app<=0 and app!=-1):
        raise ValueError("Invalid required check integration identity")
    # -1 is the documented any-source selection; null/absent is unpinned.
    return {"context":item["context"],"app_id":None if app in (None,-1) else app,"source":source}


def parse_rules(rules):
    if not isinstance(rules,list) or len(rules)>=100:
        raise ValueError("Effective ruleset evidence unavailable or not bounded")
    req=[];other=[];strict=[]
    for rule in rules:
        if not isinstance(rule,dict) or not isinstance(rule.get("type"),str):
            raise ValueError("Malformed effective branch rule")
        kind=rule["type"]
        if kind!="required_status_checks":
            other.append(kind);continue
        params=rule.get("parameters")
        if (not isinstance(params,dict) or not isinstance(params.get("required_status_checks"),list)
                or type(params.get("strict_required_status_checks_policy")) is not bool):
            raise ValueError("Incomplete effective required-status-check rule")
        strict.append(params["strict_required_status_checks_policy"])
        req.extend(requirement(item,"ruleset","integration_id") for item in params["required_status_checks"])
    return req,sorted(set(other)),strict


def parse_classic(raw):
    if (not isinstance(raw,dict) or type(raw.get("strict")) is not bool
            or not isinstance(raw.get("contexts"),list)):
        raise ValueError("Classic required check policy unavailable")
    if not isinstance(raw.get("checks"),list) or any(not isinstance(c,dict) or "app_id" not in c for c in raw["checks"]):
        raise ValueError("Classic check source bindings unavailable")
    req=[requirement(item,"classic","app_id") for item in raw["checks"]]
    names={r["context"] for r in req}
    contexts={requirement({"context":context},"classic","app_id")["context"] for context in raw["contexts"]}
    if contexts!=names:
        raise ValueError("Classic context/source lists disagree")
    return req,raw["strict"]


def dedupe_requirements(requirements):
    combined={}
    for req in requirements:
        key=(req["context"],req["app_id"])
        combined.setdefault(key,set()).add(req["source"])
    return [{"context":name,"app_id":app,"sources":sorted(sources)}
            for (name,app),sources in sorted(combined.items(),key=lambda item:(item[0][0],item[0][1] or 0))]


def observed_policy(project,reader=api_get):
    branch=quote(project.base,safe="")
    metadata=optional(reader,project,f"branches/{branch}","{name,protected,sha:.commit.sha}")
    if (not isinstance(metadata,dict) or metadata.get("name")!=project.base or type(metadata.get("protected")) is not bool
            or not isinstance(metadata.get("sha"),str) or not SHA.fullmatch(metadata["sha"])):
        return {"status":"incomplete","reason":"Target branch metadata unavailable"}
    rules=optional(reader,project,f"rules/branches/{branch}?per_page=100",
                   '[.[] | {type,parameters:(if .type=="required_status_checks" then {required_status_checks:.parameters.required_status_checks,strict_required_status_checks_policy:.parameters.strict_required_status_checks_policy} else null end)}]')
    req=[];other=[];strict=[];unknown=[]
    try:
        rr,other,strict=parse_rules(rules);req.extend(rr)
    except ValueError:unknown.append("Effective branch rules unavailable or incomplete")
    classic_status="not_reported_protected"
    if metadata["protected"]:
        classic=optional(reader,project,f"branches/{branch}/protection/required_status_checks",
                         "{strict,contexts,checks}")
        try:
            cr,cs=parse_classic(classic);req.extend(cr);strict.append(cs);classic_status="observed"
        except ValueError:
            classic_status="unknown"
            unknown.append("Classic required check settings unavailable; missing access or absence cannot be distinguished")
    extra=sorted(set(other)-NON_CHECK_RULES)
    if extra:unknown.append("Additional or unfamiliar rule types require independent validation")
    return {"status":"observed" if not unknown else "incomplete","base":metadata["sha"],
            "protected_reported":metadata["protected"],"classic_status":classic_status,
            "requirements":dedupe_requirements(req),"strict_required_reported":any(strict),
            "effective_other_rules":other,"unassessed_validation_rules":extra,"limitations":unknown}


def exact_check_data(project,sha,reader=api_get):
    if not isinstance(sha,str) or not SHA.fullmatch(sha):
        raise ValueError("Exact candidate SHA required")
    runs=optional(reader,project,f"commits/{sha}/check-runs?filter=latest&per_page=100",
                  "{total_count,check_runs:[.check_runs[] | {name,head_sha,status,conclusion,id,app_id:.app.id}]}")
    if not isinstance(runs,dict) or type(runs.get("total_count")) is not int or not isinstance(runs.get("check_runs"),list) or runs["total_count"]!=len(runs["check_runs"]) or len(runs["check_runs"])>100:
        return None
    statuses=optional(reader,project,f"commits/{sha}/status?per_page=100",
                      "{sha,total_count,statuses:[.statuses[] | {context,state,id}]}")
    if (not isinstance(statuses,dict) or statuses.get("sha")!=sha or type(statuses.get("total_count")) is not int
            or not isinstance(statuses.get("statuses"),list) or statuses["total_count"]!=len(statuses["statuses"])
            or len(statuses["statuses"])>100):
        return None
    result=[]
    for check in runs["check_runs"]:
        if (not isinstance(check,dict) or check.get("head_sha")!=sha or not isinstance(check.get("name"),str)
                or not isinstance(check.get("status"),str) or type(check.get("id")) is not int):
            return None
        app=check.get("app_id")
        if app is not None and (type(app) is not int or app<=0):return None
        status=check["status"];conclusion=check.get("conclusion")
        if status=="completed":
            state={"success":"passed","failure":"failed","timed_out":"failed","action_required":"failed",
                   "startup_failure":"failed","cancelled":"cancelled","skipped":"skipped","neutral":"neutral"}.get(conclusion,"unknown") if isinstance(conclusion,str) else "unknown"
        else:
            state="pending" if status in ("queued","in_progress","waiting","requested","pending") else "unknown"
        result.append({"context":check["name"],"kind":"check_run","app_id":app,"state":state,"id":check["id"]})
    for status in statuses["statuses"]:
        if (not isinstance(status,dict) or not isinstance(status.get("context"),str)
                or not isinstance(status.get("state"),str) or type(status.get("id")) is not int):
            return None
        result.append({"context":status["context"],"kind":"commit_status","app_id":None,
                       "state":{"success":"passed","pending":"pending","failure":"failed","error":"failed"}.get(status["state"],"unknown"),
                       "id":status["id"]})
    return sorted(result,key=lambda item:(item["context"],item["kind"],item["id"]))


def assess_requirements(requirements,data):
    results=[]
    for requirement in requirements:
        matching=[c for c in data if c["context"]==requirement["context"]]
        pinned=requirement["app_id"]
        if pinned is not None:
            valid=[c for c in matching if c["kind"]=="check_run" and c["app_id"]==pinned]
            # The status API doesn't identify the GitHub App origin. Do not
            # infer a pinned integration from bot name or similarly named status.
            uncertain=any(c["kind"]=="commit_status" or c["app_id"] is None for c in matching)
            observed=valid+[c for c in matching if c["kind"]=="commit_status"]
        else:
            valid=matching;observed=matching;uncertain=False
        if not valid:
            state="source_unverified" if matching else "missing"
        elif any(c["state"]!="passed" for c in observed):
            state="non_passing"
        elif uncertain:
            state="source_unverified"
        else:
            state="passed"
        results.append({**requirement,"status":state,"observations":matching})
    return results


def inspect(project, number, *, candidate_kind="merge",reader=api_get,pr_reader=read_pr,now=time.time):
    if candidate_kind not in ("merge","head"):
        raise ValueError("Choose an observed merge candidate or explicit head diagnostic")
    pr=pr_reader(project,number)
    result={"repository":project.repository,"pr":number,"head":pr["headRefOid"],"base":pr["baseRefOid"],
            "candidate_kind":candidate_kind,"candidate":None,"test_merge_parents_verified":False,
            "named_status_check_evidence":"unknown","merge_authorized":False,"observed_at":now()}
    if pr["state"]!="OPEN" or pr["baseRefName"]!=project.base:
        return {**result,"status":"not_eligible"}
    policy=observed_policy(project,reader);result["policy"]=policy
    if policy.get("base")!=pr["baseRefOid"]:
        return {**result,"status":"stale_or_unavailable"}
    if policy["status"]!="observed" and not policy.get("requirements"):
        return {**result,"status":"policy_incomplete","checks":[]}
    if candidate_kind=="merge":
        merge=pr.get("potentialMergeCommit")
        sha=merge.get("oid") if isinstance(merge,dict) else None
        if not isinstance(sha,str) or not SHA.fullmatch(sha):
            return {**result,"status":"merge_candidate_unavailable"}
        commit=optional(reader,project,f"git/commits/{sha}","{sha,parents:[.parents[].sha]}")
        if (not isinstance(commit,dict) or commit.get("sha")!=sha or commit.get("parents")!=[pr["baseRefOid"],pr["headRefOid"]]):
            return {**result,"candidate":sha,"status":"merge_candidate_parents_unverified"}
        result["test_merge_parents_verified"]=True
    else:
        sha=pr["headRefOid"]
    result["candidate"]=sha
    requires=policy.get("requirements",[])
    if requires:
        data=exact_check_data(project,sha,reader)
        if data is None:return {**result,"status":"check_data_unavailable"}
        result["checks"]=assess_requirements(requires,data)
    else:
        result["checks"]=[]
    # Partial observations remain useful, but don't repeat permission failures
    # or claim a passing gate when rule coverage is incomplete.
    if policy["status"]!="observed":
        return {**result,"status":"policy_incomplete"}
    # Bounded double-read: changed PR/base/rules/check outcomes invalidate any positive conclusion.
    if requires:
        latest=exact_check_data(project,sha,reader)
        if latest!=data:
            return {**result,"status":"stale","checks":[],"test_merge_parents_verified":False}
    later_policy=observed_policy(project,reader)
    later=pr_reader(project,number)
    if later!=pr or later_policy!=policy:
        return {**result,"status":"stale","checks":[],"test_merge_parents_verified":False}
    result["verified_at"]=now()
    if not requires:
        result["named_status_check_evidence"]="no_requirements_observed"
    elif all(c["status"]=="passed" for c in result["checks"]):
        result["named_status_check_evidence"]="observed_named_checks_passed"
    else:
        result["named_status_check_evidence"]="non_passing_or_unverified"
    result["status"]="review_only"
    return result
