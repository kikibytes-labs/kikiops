"""GitHub intake only. No write methods or automatic CI actions."""
from __future__ import annotations
import hashlib
import json
import re
import subprocess
import os

SHA = re.compile(r"^[0-9a-f]{40}$")
FIELDS = "number,title,url,headRefName,headRefOid,baseRefName,baseRefOid,isDraft,author,mergeable,reviewDecision,statusCheckRollup"

class Unreachable(RuntimeError):
    """No answer from GitHub itself, so nothing is known about the request."""


def request_failed(message,error=b""):
    """GitHub's own refusals name an HTTP 4xx status. Anything else may be the connection."""
    return RuntimeError(message) if re.search(rb"HTTP 4\d\d",error or b"") else Unreachable(message)


class IntakeError(RuntimeError):
    def __init__(self,message,*,quota=False):
        super().__init__(message)
        self.quota=quota

def gh_json(args):
    try:
        env={k:os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL") if k in os.environ}
        env["GH_PROMPT_DISABLED"]="1"
        p = subprocess.run(["gh",*args],capture_output=True,text=True,timeout=60,check=False,env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise IntakeError("GitHub CLI missing or request timed out") from None
    if p.returncode:
        message=(p.stderr+" "+p.stdout).lower()
        if any(term in message for term in ("rate limit","http 429","secondary rate","quota")):
            raise IntakeError("GitHub read quota/rate limit; stop without retry",quota=True)
        raise IntakeError("GitHub read failed; check CLI login and repository access")
    return json.loads(p.stdout)

def normalize(pr):
    if not isinstance(pr,dict) or any(not isinstance(pr.get(k),str) or not SHA.fullmatch(pr[k]) for k in ("headRefOid","baseRefOid")):
        raise ValueError("GitHub did not provide exact base and head SHAs")
    raw_checks=pr.get("statusCheckRollup")
    if raw_checks is not None and (not isinstance(raw_checks,list) or any(not isinstance(c,dict) for c in raw_checks)):
        raise ValueError("Malformed PR status-check evidence")
    checks = [{k: c.get(k) for k in ("__typename","name","context","workflowName","status","state","conclusion","detailsUrl","targetUrl")} 
              for c in (raw_checks or [])]
    checks.sort(key=lambda x: json.dumps(x,sort_keys=True))
    return {**{k:pr.get(k) for k in FIELDS.split(",") if k != "statusCheckRollup"},"checks":checks}

def key_for(pr):
    material = {k:v for k,v in pr.items() if k not in ("title","url")}
    digest = hashlib.sha256(json.dumps(material,sort_keys=True).encode()).hexdigest()[:24]
    return f"pr:{pr['number']}:{pr['headRefOid']}:{digest}"

def sync(queue, project):
    if not project.repository or "reviewer" not in project.roles:
        return 0
    records = gh_json(["pr","list","--repo","github.com/"+project.repository,"--base",project.base,
                       "--state","open","--limit","100","--json",FIELDS])
    if not isinstance(records,list) or len(records) >= 100:
        raise RuntimeError("PR intake may be incomplete; no changes applied")
    seen = set()
    count = 0
    normalized=[]
    for pr in records:
        evidence = normalize(pr)
        number=evidence["number"]
        if evidence["baseRefName"] != project.base or type(number) is not int or number<1 or number in seen:
            raise ValueError("Unexpected or duplicate PR identity")
        seen.add(number)
        normalized.append(evidence)
    # An enrolled correction already owns its validation and final review here.
    owned={(r["number"],r["head"]) for r in queue.db.execute("""SELECT json_extract(p.result,'$.receipt.number') AS number,
        json_extract(p.result,'$.receipt.head') AS head FROM correction_integrations i
        JOIN correction_publications p ON p.author_task=i.author_task JOIN tasks t ON t.id=i.author_task
        WHERE t.project=? AND p.status='published' AND i.status!='blocked'""",(project.name,))}
    for evidence in normalized:
        if (evidence["number"],evidence["headRefOid"]) in owned:continue
        key = key_for(evidence)
        _,new = queue.enqueue(project.name,"reviewer",key,"P2",
                              f"Review PR #{evidence['number']}: {evidence['title']}",
                              {"kind":"pr","repository":project.repository,"evidence":evidence},revive_unstarted=True)
        queue.supersede(project.name,evidence["number"],key)
        count += new
    # Closure handling prevents stale ready jobs from being reviewed.
    rows = queue.db.execute("SELECT dedupe,payload FROM tasks WHERE project=? AND role='reviewer' AND status IN ('ready','waiting_ci','waiting_owner')",(project.name,)).fetchall()
    for row in rows:
        p = json.loads(row["payload"])
        if p.get("kind") == "pr" and p["evidence"]["number"] not in seen:
            queue.supersede(project.name,p["evidence"]["number"],"closed")
    return count

def fresh(project, evidence):
    raw = gh_json(["pr","view",str(evidence["number"]),"--repo","github.com/"+project.repository,"--json",FIELDS+",state"])
    return raw.get("state") == "OPEN" and key_for(normalize(raw)) == key_for(evidence)
