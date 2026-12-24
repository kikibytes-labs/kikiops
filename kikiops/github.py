"""GitHub intake only. No write methods or automatic CI actions."""
from __future__ import annotations
import hashlib
import json
import re
import subprocess
import os

SHA = re.compile(r"^[0-9a-f]{40}$")
FIELDS = "number,title,url,headRefName,headRefOid,baseRefName,baseRefOid,isDraft,author,mergeable,reviewDecision,statusCheckRollup"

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
    if not SHA.fullmatch(pr.get("headRefOid","")) or not SHA.fullmatch(pr.get("baseRefOid","")):
        raise ValueError("GitHub did not provide exact base and head SHAs")
    checks = [{k: c.get(k) for k in ("__typename","name","context","workflowName","status","state","conclusion","detailsUrl","targetUrl")} 
              for c in (pr.get("statusCheckRollup") or [])]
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
    for pr in records:
        evidence = normalize(pr)
        if evidence["baseRefName"] != project.base or type(evidence["number"]) is not int:
            raise ValueError("Unexpected PR identity")
        seen.add(evidence["number"])
        key = key_for(evidence)
        _,new = queue.enqueue(project.name,"reviewer",key,"P2",
                              f"Review PR #{evidence['number']}: {evidence['title']}",
                              {"kind":"pr","repository":project.repository,"evidence":evidence})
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
