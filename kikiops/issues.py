"""Owner-label-driven read-only issue intake. No issue/branch/CI mutations."""
from __future__ import annotations
import hashlib
import json
from urllib.parse import quote
from .github import gh_json, SHA
from .privacy import findings

FIELDS="number,title,body,state,labels"

def issue_record(raw,label):
    if not isinstance(raw,dict) or type(raw.get("number")) is not int or raw["number"]<1:
        raise ValueError("Invalid issue identity")
    if not isinstance(raw.get("labels"),list) or any(not isinstance(l,dict) or not isinstance(l.get("name"),str) for l in raw["labels"]):
        raise ValueError("Invalid issue labels")
    if raw.get("state")!="OPEN" or label not in {l["name"] for l in raw["labels"]}:
        return None
    title,body=raw.get("title"),raw.get("body")
    if not isinstance(title,str) or not isinstance(body,str):
        raise ValueError("Incomplete issue text")
    # Do not persist issue text or include it in API/log event output.
    fingerprint=hashlib.sha256(json.dumps([raw["number"],title,body,label],ensure_ascii=True,separators=(",",":")).encode()).hexdigest()
    acceptable=len(title.encode())<=1000 and len(body.encode())<=32_000 and not findings((title+"\n"+body).encode())
    return {"number":raw["number"],"fingerprint":fingerprint,"acceptable":acceptable,"title":title,"body":body}

def remote_base(project):
    value=gh_json(["api","--hostname","github.com",f"repos/{project.repository}/git/ref/heads/{quote(project.base,safe='/')}"])
    head=value.get("object",{}).get("sha")
    if not isinstance(head,str) or not SHA.fullmatch(head):
        raise ValueError("Remote base revision unavailable")
    return head

def sync_issues(queue,project):
    if not project.repository or not project.issue_label:
        return 0
    records=gh_json(["issue","list","--repo","github.com/"+project.repository,"--state","open",
                     "--label="+project.issue_label,"--limit","100","--json",FIELDS])
    if not isinstance(records,list) or len(records)>=100:
        raise RuntimeError("Issue intake may be incomplete")
    accepted=[]
    for raw in records:
        record=issue_record(raw,project.issue_label)
        if record is None:
            raise ValueError("Issue list did not match requested opt-in label/state")
        accepted.append(record)
    active={r["number"] for r in accepted}
    if len(active)!=len(accepted):raise ValueError("Duplicate issue identity")
    count=0
    head=None
    for record in accepted:
        n,fingerprint=record["number"],record["fingerprint"]
        prefix=f"issue:{n}:{fingerprint}:"
        # Already investigated/blocked/failed text does not repeat with unrelated main changes.
        rows=queue.db.execute("SELECT dedupe,status FROM tasks WHERE project=? AND substr(dedupe,1,?)=?",
                              (project.name,len(prefix),prefix)).fetchall()
        keep={r["dedupe"] for r in rows if r["status"] not in ("ready","superseded")}
        if not record["acceptable"]:
            queue.supersede_issue(project.name,n,keep)
            marker="issue_block:"+project.name+":"+str(n)
            if queue.control(marker)!=fingerprint:
                queue.control(marker,fingerprint)
                queue.event("intake_blocked",f"Issue #{n} text may be sensitive or exceeds bounds; inspect privately.")
            continue
        if not keep:
            if head is None:head=remote_base(project)
            key=prefix+head
            _,new=queue.enqueue(project.name,project.issue_role,key,project.issue_priority,
                              f"Analyze opted-in issue #{n}",{"kind":"issue","repository":project.repository,
                              "number":n,"fingerprint":fingerprint,"head":head,"base":project.base,"label":project.issue_label},revive_unstarted=True)
            count+=new;keep.add(key)
        queue.supersede_issue(project.name,n,keep)
    for row in queue.db.execute("SELECT payload FROM tasks WHERE project=? AND status IN ('ready','waiting_ci','waiting_owner')",(project.name,)).fetchall():
        payload=json.loads(row["payload"])
        if payload.get("kind")=="issue" and payload["number"] not in active:
            queue.supersede_issue(project.name,payload["number"])
    return count

def fresh_issue(project,payload):
    if not project.issue_label or payload.get("label")!=project.issue_label or payload.get("base")!=project.base or payload.get("repository")!=project.repository:
        return None
    raw=gh_json(["issue","view",str(payload["number"]),"--repo","github.com/"+project.repository,"--json",FIELDS])
    record=issue_record(raw,project.issue_label)
    if not record or not record["acceptable"] or record["number"]!=payload["number"] or record["fingerprint"]!=payload["fingerprint"]:
        return None
    if remote_base(project)!=payload["head"]:
        return None
    return record
