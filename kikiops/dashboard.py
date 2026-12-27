"""One change per finding or grouped fix, with the controller's own task links."""
from collections import Counter, defaultdict
from pathlib import Path

from .autonomy import SWITCHED_OFF
from .dashboard_security import serve_dashboard
from .dashboard_snapshot import read

PAGE_SIZE = 200
PHASE = {"discovery":"discovery", "issue":"discovery", "defect_proposal":"implementation",
         "proposal":"implementation", "proposal_review":"review", "local_validation":"validation",
         "pr":"review", "integration_review":"final_review", "integration_review_before_checks_needed":"final_review"}
PUBLIC = ("id","project","role","severity","title","status","has_report")


def page_of(items, page):
    page = max(0, min(page, (len(items)-1)//PAGE_SIZE))
    return items[page*PAGE_SIZE:(page+1)*PAGE_SIZE], page


def waiting_reason(link):
    """Why a finished fix cannot go on yet. Neither is a failure of the fix."""
    if link.get("continuation") == "waiting_checks":
        return "The final reviewer wants checks that KikiOps does not run yet: "+(link.get("needs") or "see the private log")
    if link.get("base_failing"):
        return "The base branch itself fails "+", ".join(link["base_failing"])+". This fix continues when it passes there."
    return ""


BUSY = {"implementation":"An agent is writing the fix", "review":"An agent is reviewing the fix", "rework":"An agent is preparing a new recommendation",
        "validation":"Its checks are running", "final_review":"An agent is doing the final review"}
QUEUED = {"implementation":"writing the fix", "review":"the review", "rework":"a new recommendation", "validation":"its checks", "final_review":"the final review"}


def next_step(group, waits):
    """What happens next to a change that is not finished. The queue's own rules supply every waiting reason."""
    first, link = group["findings"][0], group["link"]
    if first["status"] in ("merged","dropped"):
        return ""
    if first.get("revision"):
        return "Waits for your decision"
    present = [t for t in group["tasks"] if t["id"] == first["author_task"] or t.get("author") == first["author_task"] or t["id"] == link.get("validation")
               or t.get("rework") == first["id"]] if first["status"] != "open" else []
    for t in present:
        if t["status"] == "running":
            return BUSY.get(t["phase"], "An agent is working on it")
    if not waits or waits["hold"]:
        return waits.get("hold", "")
    if first["status"] == "open":
        return waits["open"].get(str(first["id"]), waits["open"].get(first["id"], ""))
    if any(t["status"] == "interrupted" for t in present):
        return "Continues its interrupted step with the next run"
    if group["waiting"]:
        return group["waiting"]
    for t in present:
        if t["status"] == "ready":
            limited = waits["local" if t["phase"]=="validation" else "model"]
            return limited+". Then press Start KikiOps, or wait for the next daily run" if limited else "Next up: "+QUEUED.get(t["phase"], "the next step")
    if link.get("publication") in ("enrolled","ready"):
        return "The Mac opens its pull request next"
    if link.get("integration") == "waiting_lane":
        return "Waits for another merge to finish"
    if link.get("integration") == "exported":
        return "Approved. The Mac merges it next"
    if link.get("integration") == "enrolled":
        return "The Mac checks next whether it can be merged"
    return "Continues with the next run"


def group_changes(snapshot, tasks):
    """A discovery may lead to multiple fixes. Only group findings the backend assigned together."""
    groups = {}
    authors = {}
    for f in sorted(snapshot["findings"], key=lambda f:f["id"]):
        author = f["author_task"]
        root = f["id"]
        if author and f["status"] in ("fixing","merged"):
            root = authors.setdefault(author, root)
        group = groups.setdefault(root, {"findings":[], "ids":set(), "authors":set()})
        group["findings"].append(f)
        group["ids"].add(f["source_task"])
        if author:
            group["authors"].add(author)
    by_finding = {f["id"]:g for g in groups.values() for f in g["findings"]}
    for task in tasks.values():
        if task.get("rework") in by_finding:
            by_finding[task["rework"]]["ids"].add(task["id"])
        for number in task.get("offered", []):
            if number in by_finding:
                by_finding[number]["authors"].add(task["id"])
    links = {link["author"]:link for link in snapshot["links"]}
    children = defaultdict(set)
    for t in tasks.values():
        if t.get("author"):
            children[t["author"]].add(t["id"])
    for author, link in links.items():
        if link["validation"]:
            children[author].add(link["validation"])
    for root, group in groups.items():
        for author in group["authors"]:
            group["ids"].add(author)
            group["ids"].update(children[author])
        group["ids"].intersection_update(tasks)
        if not group["ids"]:
            continue
        findings = group["findings"]
        first = findings[0]
        linked = [tasks[n] for n in sorted(group["ids"])]
        group["link"] = links.get(first["author_task"]) or {}
        current = max(linked, key=lambda t:(t["status"]=="running",t["status"]=="ready",t["updated"],t["id"]))
        held = first.get("revision")
        if held:
            current = next((t for t in reversed(linked) if t.get("rework")==root), current)
        state = "waiting_owner" if held else first["status"]
        # What is left from an earlier try says nothing about an open finding.
        if state == "open" and current.get("rework") != root:
            pass
        elif state in ("fixing","open","owner"):
            state = current["status"] if current["status"] in ("running","ready","failed","interrupted") else state
            group["waiting"] = "" if state == "open" else waiting_reason(group["link"])
            if group["waiting"] and state not in ("running","ready"):
                state = "waiting_ci"
        stages = {}
        for t in linked:
            stages[t["phase"]] = {k:t[k] for k in ("phase","status","id")}
        group["row"] = {"review_id":root, "project":first["project"], "id":current["id"],
                        "title":" · ".join(f["title"] for f in findings), "status":state, "steps":len(linked),
                        "waiting":group.get("waiting",""), "recent":max(first["updated"],current["updated"]), "stages":list(stages.values())}
        group["tasks"] = linked
        group.setdefault("waiting","")
        group["row"]["next"] = next_step(group, snapshot.get("waits") or {})
    return {root:g for root,g in groups.items() if g["ids"]}


def check_progress(group):
    # A failed check on the unfixed code is regression evidence, not the result of the fix.
    checks = [t for t in group["tasks"] if t["phase"]=="validation" and t.get("variant")!="regression"
              and t["status"]!="superseded"]
    if not checks:
        return None
    first, now = group["findings"][0], group["link"].get("validation")
    present = [t for t in checks if first["status"] not in ("open","dropped") and (t["id"] == now or t.get("author") == first["author_task"])]
    current = (present or checks)[-1]
    counts = Counter(c["status"] for c in current["checks"])
    if not counts and current["status"] in ("ready","running"):
        counts["running" if current["status"]=="running" else "queued"] = 1
    return dict(task=current["id"], review_id=group["row"]["review_id"], project=current["project"],
                number=group["link"].get("pr"), observed=max([current["updated"]]+[c.get("when") or 0 for c in current["checks"]]),
                counts=counts, total=sum(counts.values()), local=True, waiting=group["row"]["waiting"], earlier=not present and first["status"] != "merged",
                finished=sum(n for k,n in counts.items() if k in ("passed","failed","timeout","interrupted","blocked")))


def detail(group, selected, live):
    row = group["row"]
    link = group["link"]
    first = group["findings"][0]
    steps, thread, checks = [], [], []
    for task in group["tasks"]:
        entry = {k:task[k] for k in ("id","title","role","status","created","updated","phase","started","kind")}
        if task["id"] == link.get("author") and link.get("pr"):
            entry.update(pr=link["pr"], published=link["published"])
        if task["id"] == row["id"] and first.get("revision"):
            entry["status"] = "waiting_owner"
        steps.append(entry)
        if task.get("summary") or task.get("feedback"):
            thread.append(dict(task=task["id"], role=task["role"], phase=task["phase"], when=task["updated"],
                               summary=task.get("summary",""), findings=task.get("findings",[]),
                               next=task.get("next",""), feedback=task.get("feedback")))
        for c in task.get("checks", []):
            checks.append(dict(c, task=task["id"], variant=task.get("variant") or "candidate"))
    patches = [dict(task=t["id"],digest=t["patch"]) for t in group["tasks"] if live and t.get("patch")]
    action = None
    if live and first.get("binding") and not first.get("revision"):
        stuck = any(t["status"] == "interrupted" and t.get("author", first["author_task"]) == first["author_task"] for t in group["tasks"])
        name = "retry" if first["status"] == "dropped" else "continue" if first["status"] == "open" or stuck else None
        if row["next"] == SWITCHED_OFF:
            name = None
        action = name and dict(finding=first["id"], action=name, revision=first["binding"])
    review = dict(id=row["review_id"], next=row["next"], tries=first.get("tries",0), action=action, current=row["id"], title=row["title"], steps=steps,
                  merged=link.get("integrated") if link.get("integration")=="integrated" else None,
                  state=row["status"], pr=link.get("pr"), note=row["waiting"] or first["note"], approved=bool(first["owner_approved"]))
    evidence = dict(thread=thread[-32:], truncated=len(thread)>32, checks=checks, patches=patches)
    owner = None
    if first.get("revision") and selected == row["id"]:
        owner = dict(finding=first["id"], author=selected, revision=first["revision"] if live else None,
                     can_deny=live, by_hand=bool(first.get("by_hand")), discussion=[], approve="continue",
                     report=dict(summary=first["note"] or first["title"], risk="UNKNOWN"))
    return review, evidence, owner


def project_view(snapshot, status="all", page=0, task_id=0, review_id=0, *, live=False):
    tasks = {}
    alive = bool(snapshot.get("alive"))
    for raw in snapshot["tasks"]:
        t = dict(raw)
        if t["status"] == "running" and not alive:
            t["status"] = "interrupted"
        t["phase"] = "rework" if t.get("rework") else PHASE.get(t["kind"],"analysis")
        if t["status"] == "waiting_owner" and (live or t.get("author") or t.get("offered")):
            t["recorded"] = t["status"]
            t["status"] = "submitted" if t["has_report"] else "interrupted"
        tasks[t["id"]] = t
    groups = group_changes(snapshot, tasks)
    refs, alerts, ci = {}, [], []
    for root, group in groups.items():
        row = group["row"]
        for n in group["ids"]:
            refs.setdefault(n, root)
        if row["status"] == "waiting_owner":
            alerts.append(dict(row, change_title=row["title"], updated=row["recent"]))
        progress = check_progress(group)
        if progress:
            ci.append(progress)
    needs_you = list(alerts)
    for alert in alerts:
        alert["waiting_count"] = len(alerts)
        tasks[alert["id"]]["status"] = "waiting_owner"
    for t in tasks.values():
        if t["status"] in ("failed","interrupted"):
            alerts.append(dict(id=t["id"], review_id=refs.get(t["id"]), status=t["status"],
                               title=t["title"], updated=t["updated"]))
    rows = sorted((g["row"] for g in groups.values()), key=lambda r:(r["status"]!="waiting_owner",
                  r["status"]!="running", -r["recent"]))
    if not live and not rows:
        for t in tasks.values():
            refs[t["id"]] = t["id"]
            rows.append(dict(review_id=t["id"], id=t["id"], title=t["title"], project=t["project"], steps=1,
                        status=t["status"],stages=[dict(phase=t["phase"],id=t["id"],status=t["status"])]))
    review_page, rp = page_of(rows,page)
    ordered = sorted(tasks.values(), key=lambda t:(t["status"]!="running",t["status"]!="ready",
                     t["severity"] if t["status"]=="ready" else "",-t["updated"]))
    visible = [t for t in ordered if (not review_id or t["id"] in groups.get(review_id,{}).get("ids",{review_id} if not live else set()))
               and (status=="all" or t["status"]==status or (status=="attention" and t["status"] in ("failed","interrupted")))]
    subset, tp = page_of(visible,page)
    # A discovery can have separate decisions. Count findings in the owner alert, tasks on the map.
    roles = defaultdict(Counter)
    for t in ordered:
        if t["status"] in ("running","ready","waiting_ci","waiting_owner"):
            roles[t["role"]][t["status"] if t["status"] in ("ready","running") else "waiting"] += 1
    selected = tasks.get(task_id)
    review = owner = evidence = None
    if selected:
        selected = dict(selected, events=[e for e in snapshot["events"] if e["task_id"]==task_id][:100])
        group = groups.get(review_id or refs.get(task_id))
        if group and task_id in group["ids"]:
            review, evidence, owner = detail(group, task_id, live)
        elif selected.get("checks"):
            evidence = dict(thread=[], checks=[dict(c,task=task_id) for c in selected["checks"]], patches=[])
    train = snapshot["train"]
    running = next((t for t in ordered if t["status"]=="running"), None)
    control = snapshot["control"]
    paused = control.get("paused")=="1"
    limits = snapshot.get("limits",[None,None])
    waits = snapshot.get("waits") or {}
    public = lambda task:{k:task[k] for k in PUBLIC}
    return dict(session=dict(mode="autopilot" if live else "monitor", phase=("stopping" if paused else "running") if alive else "stopped",
                             model_limit=limits[0], local_limit=limits[1], plans=waits.get("usage",[]), idle=waits.get("idle",""), search=waits.get("search"), operator_paused=control.get("operator_paused")=="1"),
                counts=Counter(t["status"] for t in ordered), paused=paused, running=public(running)|{"updated":running["updated"]} if running else None,
                controller_state=control.get("controller_state","unknown"), controller_observed_at=control.get("controller_observed_at"),
                recovery_pending=control.get("recovery_pending")=="1", controller_stop_reason=None,
                roles=[dict(role=k,ready=c["ready"],running=c["running"],waiting=c["waiting"]) for k,c in roles.items()],
                events=snapshot["events"][:100], tasks=[public(t) for t in subset], total=len(visible), page=tp, page_size=PAGE_SIZE,
                dispatches_last_24h=snapshot["usage"][0], local_dispatches_last_24h=snapshot["usage"][1],
                integration_train=dict(entries=train[:200],truncated=len(train)>200), changes=snapshot["changes"],
                needs_you=needs_you,
                alerts=alerts, review_ids=refs, phases={n:t["phase"] for n,t in tasks.items()},
                reviews=dict(entries=review_page,total=len(rows),page=rp), review=review, detail=selected,
                owner=owner, evidence=evidence, ci=dict(entries=ci,truncated=snapshot["truncated"]), truncated=snapshot["truncated"])


def dashboard_status(state, status="all", page=0, task_id=0, review_id=0):
    return project_view(read(state, selected=task_id),status,page,task_id,review_id)


def serve(state, port, *, autopilot=None, open_browser=False):
    page = (Path(__file__).parent/"dashboard.html").read_bytes()
    if autopilot:
        page = page.replace(b">Local dashboard<", b">Live &middot; Mac + VM<").replace(
            b"Unlock dashboard</h1>", b"Unlock live KikiOps</h1>")
        from .dashboard_host import AutopilotView
        host = AutopilotView(autopilot)
        try:serve_dashboard(page,host.status,port,"KikiOps · Autopilot",host=host,open_browser=open_browser)
        finally:
            if host.close():
                print("Stopping KikiOps after its current step. Work already running in the VM finishes there.",flush=True)
    else:
        serve_dashboard(page,lambda *args:dashboard_status(state,*args),port,"KikiOps Monitor",open_browser=open_browser)
