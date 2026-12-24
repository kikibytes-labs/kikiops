"""Read-only, exact-revision dependency inventory. Never run a package manager."""
from __future__ import annotations
import hashlib
import json
from .github import SHA
from .runner import git,current_base
from .dependency_paths import classify

def _paths(data):
    if len(data)>8_000_000:raise ValueError("Dependency inventory exceeds path bound; narrow manually")
    try:paths=data.decode("utf-8").split("\0")
    except UnicodeError:raise ValueError("Non-UTF-8 repository paths require manual review") from None
    if paths[-1]!="":raise ValueError("Incomplete Git path listing")
    return paths[:-1]

def _exact(project,sha):
    if not isinstance(sha,str) or not SHA.fullmatch(sha):
        raise ValueError("Explicit full local commit SHA required")
    if git(project.path,"rev-parse",sha+"^{commit}").decode().strip()!=sha:
        raise ValueError("Local commit SHA mismatch")

def inventory(project,head,base=None):
    _exact(project,head)
    if base is not None:_exact(project,base)
    existing=set(_paths(git(project.path,"ls-tree","-r","--name-only","-z",head)))
    changed=set(_paths(git(project.path,"diff","--no-ext-diff","--no-textconv","--no-renames","--name-only","-z",base,head,"--"))) if base else set()
    files=[]
    for path in sorted(existing|changed):
        kind=classify(path)
        if kind:
            files.append({"path":path,"ecosystem":kind[0],"kind":kind[1],
                          "present_at_head":path in existing,"changed":path in changed})
    if len(files)>1000:raise ValueError("Dependency inventory exceeds manifest bound; narrow manually")
    return {"project":project.name,"head":head,"base":base,"files":files,
            "changed_other_files":len(changed-{r["path"] for r in files}),
            "risk":"UNASSESSED","verdict":"manual_dependency_review_required",
            "checks":["Inspect actual direct and transitive dependency/lockfile diff and source usage",
                      "Verify upstream release notes, advisories, provenance and supported SDK/peer constraints",
                      "Determine behavior, runtime and supply-chain impact; verify exact-candidate tests and CI requirements"],
            "package_manager_executed":False,"network_accessed":False,"merge_authorized":False}

MAX_REVIEW_DIFF=200_000

def review_plan(project,head,base):
    """Bind exact existing candidate to local target, full diff, and scope.

    No package downloads, source execution, ref writes, CI or merge authority.
    The owner must prepare the candidate separately.
    """
    if "reviewer" not in project.roles:raise ValueError("Reviewer role not allowlisted")
    _exact(project,head);_exact(project,base)
    if base!=current_base(project):raise ValueError("Candidate base is not the current local target")
    if head==base:raise ValueError("No candidate change")
    # Non-descendant or missing ancestry is not a current candidate.
    git(project.path,"merge-base","--is-ancestor",base,head)
    report=inventory(project,head,base)
    changed=[item for item in report["files"] if item["changed"]]
    if not changed:raise ValueError("No recognized dependency files changed")
    # A binary diff is not sufficient review evidence. Refuse rather than truncate
    # or imply equivalence; use manual review for e.g. binary lockfiles.
    stats=git(project.path,"diff","--no-ext-diff","--no-textconv","--no-renames","--numstat","-z",base,head,"--")
    if len(stats)>8_000_000 or any(record.startswith(b"-\t-\t") for record in stats.split(b"\0")):
        raise ValueError("Binary or oversized dependency candidate requires manual review")
    diff=git(project.path,"diff","--no-ext-diff","--no-textconv","--no-color","--no-renames","--full-index",base,head,"--")
    if not diff or len(diff)>MAX_REVIEW_DIFF:
        raise ValueError("Full dependency diff is missing or too large for bounded review")
    try:diff.decode("utf-8")
    except UnicodeError:raise ValueError("Non-UTF-8 dependency diff requires manual review") from None
    plan={"format":1,"project":project.name,"target_branch":project.base,"base":base,"head":head,
          "changed_dependency_files":changed,"changed_other_files":report["changed_other_files"],
          "diff_sha256":hashlib.sha256(diff).hexdigest(),"diff_bytes":len(diff),
          "risk":"UNASSESSED","remote_base_verified":False,"checks_verified":False,"merge_authorized":False}
    digest=hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()
    return {"plan":plan,"plan_sha256":digest},diff

def enqueue_review(queue,project,head,base,approved_digest,priority="P2"):
    envelope,_=review_plan(project,head,base)
    if approved_digest!=envelope["plan_sha256"]:
        raise ValueError("Exact dependency review plan digest approval required")
    return queue.enqueue(project.name,"reviewer","dependency-review:"+approved_digest,priority,
                         "Review owner-prepared dependency candidate",
                         {"kind":"dependency_review","head":head,"base":base,"plan_sha256":approved_digest})
