"""One Mac-side command that runs the engineering cycle and hands work between stages.

The VM decides and the Mac sends. Each pass settles host work (merge, observe,
close, publish, base update), then lets the VM work until it needs the host again.
Everything durable lives in the existing journals, so any run may stop anywhere.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from .config import integer, read_private
from .github import SHA, Unreachable
from .merge_broker import BRANCH
from .store import controller_lock

PASSES = 500  # Several per fix. Every one but the last made progress.
POLL_SECONDS = 20
SESSION_SECONDS = 8*60*60
SETTLE_SECONDS = 15
ATTEMPTS = 8
BRANCH_WAIT = 600
BRANCH_SENDS = 3
MAX_BASE_PACK = 256*1024*1024
ERRORS = (ValueError, RuntimeError, OSError, LookupError, TypeError, subprocess.SubprocessError)


# ---- VM side ---------------------------------------------------------------

def session_running(config):
    try:
        with controller_lock(config.state):return False
    except RuntimeError:return True


def start_session(queue, config, config_path):
    """Start one detached live session, so a dropped connection never kills an agent."""
    import sys
    from .autonomy import resume_for_cycle
    from .config import live_providers_authorized
    if not live_providers_authorized(config):raise ValueError("Live agent runs are not enabled")
    if session_running(config):return {"started": False}
    from .controller import heal_after_restart
    with controller_lock(config.state, wait=2):heal_after_restart(queue, config)
    resume_for_cycle(queue, config)
    if queue.control("paused") == "1":return {"started": False}
    fd = os.open(config.state/"session.log", os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW, 0o600)
    try:
        subprocess.Popen([sys.executable, "-m", "kikiops", "--config", str(config_path), "run", "--live"], stdin=subprocess.DEVNULL,
                         stdout=fd, stderr=fd, start_new_session=True, cwd=Path(__file__).resolve().parent.parent)
    finally:os.close(fd)
    return {"started": True}


def observe(queue, config, project):
    from .runner import current_base
    return {"running": session_running(config), "paused": queue.control("paused") == "1",
            "base": current_base(project), "progress": queue.db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]}


def accept_base(queue, config, project, old, new, stream):
    """Fast-forward the managed base with verified objects. Working files stay untouched."""
    from .autonomy import move_fixes
    from .correction import GitCleanupUnconfirmed, _base, _git
    from .host_security import storage_preflight
    if any(not isinstance(v, str) or not SHA.fullmatch(v) for v in (old, new)) or old == new:raise ValueError("Distinct exact commits required")
    from .controller import heal_after_restart
    with controller_lock(config.state):
        heal_after_restart(queue, config)
        if queue.control("recovery_pending") == "1":raise ValueError("Interrupted work must be inspected before the base moves")
        try:
            if _base(project) == new:return {"base": new}
            if _base(project) != old:raise ValueError("Managed base already changed")
            with tempfile.TemporaryFile(dir=config.state) as pack:
                size = 0
                while chunk := stream.read(1024*1024):
                    size += len(chunk)
                    if size > MAX_BASE_PACK:raise ValueError("Base update exceeds its bound")
                    pack.write(chunk)
                pack.seek(0);storage_preflight(project.path, required_bytes=size*4, allocation_units=4)
                _git(project.path, "index-pack", "--stdin", "--fix-thin", "--strict", input_file=pack)
            # Exit status proves ancestry and that no reachable new object is missing.
            _git(project.path, "merge-base", "--is-ancestor", old, new)
            _git(project.path, "rev-list", "--objects", "--quiet", new, "--not", old)
            # Fixes first: if this stops halfway, repeating it reaches the same result.
            move_fixes(queue, config, project, new)
            _git(project.path, "update-ref", "refs/heads/"+project.base, new, old)
            if _base(project) != new:raise ValueError("Managed base update unconfirmed")
        except GitCleanupUnconfirmed:
            queue.pause("Base update cleanup requires verification", recovery=True)
            raise
    return {"base": new}


# ---- Mac side --------------------------------------------------------------

class PatientReads:
    """Repeats a read that found no connection, for about two minutes in all. A write is only ever sent once.

    Once that time is used up, later reads fail at once until one succeeds again.
    """
    DELAYS = (5, 15, 30, 60)

    def __init__(self, transport, sleep=time.sleep):self.transport, self.sleep, self.left = transport, sleep, list(self.DELAYS)

    def request(self, method, path, payload=None):
        while True:
            try:value = self.transport.request(method, path, payload)
            except Unreachable:
                if method != "GET" or not self.left:raise
                self.sleep(self.left.pop(0));continue
            self.left = list(self.DELAYS)
            return value


def unresolved(queue):
    row = queue.db.execute("SELECT * FROM broker_operations WHERE status!='acknowledged' ORDER BY rowid LIMIT 1").fetchone()
    return dict(row) if row else None


def remote_base(broker):
    policy = broker.enrollment["policy"];envelope = {"evidence": {"repository": policy["repository"]}, "target": policy["base"]}
    if broker.api(envelope, "").get("id") != policy["repository_id"]:raise ValueError("Allowlisted repository mismatch")
    sha = broker.api(envelope, "/git/ref/heads/"+policy["base"]).get("object", {}).get("sha")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):raise ValueError("Exact base commit required")
    return sha


def integrate(broker, events, sleep=time.sleep):
    """Merge the next reviewed export. An unsendable one is given back, never left holding the lane."""
    row = unresolved(broker.queue);envelope = json.loads(row["envelope"]) if row else broker.vm.next()
    if not envelope:return False
    operation = envelope["operation_id"];problem = None
    for attempt in range(ATTEMPTS):
        if attempt:sleep(SETTLE_SECONDS)
        try:
            if broker.step(envelope)["status"] == "acknowledged":return True
            continue  # Sent, and GitHub is still merging. The next look only reads.
        except ValueError as error:problem = error
        row = unresolved(broker.queue)
        # Newer code landed first. This exact merge can never be sent, so do not wait or mark it ready.
        if row and row["status"] in ("claim_intent", "claimed") and remote_base(broker) != envelope["evidence"]["base"]:break
        if not row or row["status"] != "claimed" or broker.marked(envelope) == "ready":continue
        try:broker.mark_ready(operation, events)
        except ValueError as error:problem = error
    row = unresolved(broker.queue)
    if row and row["status"] in ("claim_intent", "claimed"):
        broker.cancel(operation)
        return True
    if row and row["status"] == "sent":
        # Never resent and never assumed failed. Say so on every run until it settles.
        raise RuntimeError(f"GitHub has not confirmed the merge of PR #{envelope['evidence']['pr']}. If this stays, merge or close that PR by hand; KikiOps will notice"
                           +(f". Last answer: {problem}" if problem else ""))
    if problem:raise problem
    return False


def observe_candidate(broker, fetch, sleep=time.sleep):
    """Report one published PR's merge candidate. One that cannot be read yet never hides the others."""
    tried = set();failure = None
    while (request := broker.vm.next_candidate()) and request.get("author_task") not in tried:
        tried.add(request.get("author_task"))
        # When newer code has landed, the next pass moves the fix onto it instead.
        if remote_base(broker) != request["base"]:continue
        try:
            for attempt in range(ATTEMPTS):
                if attempt:sleep(SETTLE_SECONDS)
                if broker.candidate(request, fetch)["status"] not in ("mergeability_pending", "waiting_lane"):return True
        except ERRORS as error:failure = failure or error
    if failure:raise failure
    return False


def close_abandoned(broker):
    """Close a KikiOps draft whose work was sent back, so pull requests never pile up."""
    vm = broker.vm;request = vm.call({"action": "next_abandoned"})
    if not request:return False
    policy = broker.enrollment["policy"]
    if (set(request) != {"schema", "controller_id", "project", "author_task", "pr", "head"} or request["controller_id"] != broker.enrollment["controller_id"]
            or request["project"] != broker.enrollment["project"] or not SHA.fullmatch(str(request["head"]))):raise ValueError("Abandoned draft differs from the host enrollment")
    integer(request["pr"], 1, 2**63-1, "pr")
    envelope = {"evidence": {"repository": policy["repository"], "pr": request["pr"], "head": request["head"]}, "target": policy["base"]}
    if broker.api(envelope, "").get("id") != policy["repository_id"] or broker.transport.request("GET", "user").get("id") != policy["account_id"]:
        raise ValueError("Allowlisted repository or account mismatch")
    pr = broker.api(envelope, f"/pulls/{request['pr']}")
    # Someone who pushed to, retargeted, closed or merged this PR has taken it over.
    try:
        broker.pr_identity(pr, envelope)
        ours = pr.get("merged") is not True and pr.get("state") == "open" and (pr.get("draft") is True or broker.marked(envelope) is not None)
    except ValueError:ours = False
    if ours:
        # Before the draft closes, so an interruption right after it cannot forget the branch.
        broker.queue.db.execute("INSERT INTO broker_branches VALUES(?,?,?,?,'wanted',0,?) ON CONFLICT DO UPDATE SET status='wanted' WHERE status='left'",
                                (policy["repository"].lower(), request["pr"], request["head"], request["author_task"], time.time()))
        broker.api(envelope, f"/pulls/{request['pr']}", "PATCH", {"state": "closed"})
        if broker.api(envelope, f"/pulls/{request['pr']}").get("state") != "closed":raise ValueError("Draft closure unconfirmed")
    vm.call({"action": "abandoned_ack", "author_task": request["author_task"], "pr": request["pr"], "closed": ours})
    return True


def remove_branches(broker, now=time.time):
    """Delete the branch of each PR that KikiOps closed or merged, if it is still exactly what KikiOps published.

    One request is journaled before it is sent. Only a later look that still finds the same commit allows another.
    """
    policy = broker.enrollment["policy"];repository = policy["repository"].lower();db = broker.queue.db;failure = None
    db.execute("""INSERT OR IGNORE INTO broker_branches SELECT repository,json_extract(envelope,'$.evidence.pr'),json_extract(envelope,'$.evidence.head'),
        json_extract(envelope,'$.evidence.author_task'),'wanted',0,? FROM broker_operations WHERE repository=? AND status='acknowledged' AND json_extract(outcome,'$.status')='merged'""", (now(), repository))
    rows = db.execute("SELECT * FROM broker_branches WHERE repository=? AND status IN ('wanted','sent') ORDER BY updated LIMIT 20", (repository,)).fetchall()
    if not rows:return False
    ask = lambda suffix, method="GET":broker.transport.request(method, f"repos/{policy['repository']}{suffix}")
    if ask("").get("id") != policy["repository_id"] or broker.transport.request("GET", "user").get("id") != policy["account_id"]:raise ValueError("Allowlisted repository or account mismatch")
    for row in rows:
        settle = lambda status:db.execute("UPDATE broker_branches SET status=?,updated=? WHERE repository=? AND pr=? AND head=?", (status, now(), repository, row["pr"], row["head"]))
        try:
            pr = ask(f"/pulls/{row['pr']}");branch = str((pr.get("head") or {}).get("ref"));name = re.fullmatch(BRANCH, branch)
            try:broker.pr_identity(pr, {"evidence": {"pr": row["pr"], "head": row["head"]}, "target": policy["base"]})
            except ValueError:name = None
            # Reopened, pushed to or used for another PR: it belongs to whoever did that.
            if not name or int(name[1]) != row["author_task"] or pr.get("state") != "closed" or ask(f"/pulls?state=open&head={policy['repository'].split('/')[0]}:{branch}&per_page=1"):
                settle("left");continue
            def commit():
                refs = ask("/git/matching-refs/heads/"+branch)
                if not isinstance(refs, list):raise ValueError("Branch lookup incomplete")
                return next((r["object"]["sha"] for r in refs if r.get("ref") == "refs/heads/"+branch), None)
            at = commit()
            if at != row["head"]:
                settle("left" if at else "gone");return True
            if row["status"] == "sent" and now()-row["updated"] < BRANCH_WAIT:continue
            if row["sends"] >= BRANCH_SENDS:raise ValueError(f"GitHub kept the branch {branch} of the finished PR #{row['pr']}. Delete it by hand")
            if db.execute("UPDATE broker_branches SET status='sent',sends=sends+1,updated=? WHERE repository=? AND pr=? AND head=? AND status=? AND sends=?",
                          (now(), repository, row["pr"], row["head"], row["status"], row["sends"])).rowcount != 1:continue
            try:ask("/git/refs/heads/"+branch, "DELETE")
            except RuntimeError:pass  # Whatever the answer, only reading tells.
            if commit() is None:
                settle("gone");return True
        except ERRORS as error:failure = failure or error
    if failure:raise failure
    return False


def publish(bridge, enrollment, folder, transport, moved=lambda: False):
    """Settle one publication. One that cannot be settled now never hides the others."""
    tried = set();failure = None
    while (request := bridge.call({"action": "next_publication"})) and request.get("author_task") not in tried:
        tried.add(request.get("author_task"))
        try:return _publish_one(bridge, enrollment, folder, transport, request, moved)
        except ERRORS as error:failure = failure or error
    if failure:raise failure
    return False


def _publish_one(bridge, enrollment, folder, transport, request, moved):
    from .publisher import TakenOver, never_requested, publish_next
    if set(request) != {"author_task", "approval_digest", "withdrawn"} or type(request["withdrawn"]) is not bool:raise ValueError("Exact publication request required")
    policy = enrollment["policy"];withdrawn = request.pop("withdrawn") or moved()
    exact = {"schema": 1, "controller_id": enrollment["controller_id"], "project": enrollment["project"], **request,
             **{k: policy[k] for k in ("repository", "repository_id", "account_id", "workflow_tree_digest")}, "publication_events": "push_pull_request_only"}
    try:
        # Withdrawn or outdated work is only settled: finish reading a request already sent, or end it unsent.
        if not withdrawn or not never_requested(exact, folder, withdrawn=True, transport=transport):
            publish_next(bridge, exact, folder, transport)
            return True
    except TakenOver as taken:
        bridge.call({"action": "publication_taken", **request, "pr": taken.number})
        return True
    except ERRORS:
        if not never_requested(exact, folder, withdrawn=withdrawn, transport=transport):raise
    bridge.call({"action": "publication_unsent", **request})
    return True


def sync_base(broker, checkout, folder, send):
    """Bring newly merged code to the VM, whoever merged it. Fixes in progress move with it."""
    from .correction import GitCleanupUnconfirmed, _git
    from .revisions import fetch_exact
    current = broker.vm.call({"action": "observe"})
    if current["running"]:return False
    policy = broker.enrollment["policy"];new = remote_base(broker);old = current["base"]
    if not isinstance(old, str) or not SHA.fullmatch(old):raise ValueError("Exact base commits required")
    if new == old:return False
    with tempfile.TemporaryDirectory(prefix="base-", dir=folder) as tmp:
        path = Path(tmp)/"objects.git"
        # The checkout only lends existing objects. Its refs, index and files are never written.
        fetch_exact(path, policy["repository"], [new], borrow=checkout)
        try:_git(path, "merge-base", "--is-ancestor", old, new)
        except GitCleanupUnconfirmed:raise
        except ValueError:raise ValueError(f"{policy['base']} was rewritten on GitHub, so KikiOps cannot follow it. Someone must reset its copy") from None
        with open(Path(tmp)/"base.pack", "w+b") as pack:
            _git(path, "pack-objects", "--revs", "--thin", "--stdout", "-q", data=f"{new}\n^{old}\n".encode(), output=pack, limit=MAX_BASE_PACK)
            pack.flush();pack.seek(0)
            if send(old, new, pack) != {"base": new}:raise ValueError("VM base update unconfirmed")
    return True


def report_editing(bridge, checkout, base):
    """Tell the VM which files a person is changing here. Reads names only and writes nothing."""
    from .revisions import local_git_env
    def names(*args):
        found = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, timeout=60, env=local_git_env())
        if found.returncode:raise ValueError("The files being edited could not be read")
        return {os.fsdecode(n) for n in found.stdout.split(b"\0") if n}
    paths = names("diff", "--name-only", "--no-renames", "-z", "HEAD")|names("ls-files", "--others", "--exclude-standard", "-z")
    # Committed here but not merged yet. Until this checkout has fetched the base, unpushed commits stand in.
    try:paths |= names("diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD")
    except ValueError:paths |= names("log", "--name-only", "--no-renames", "--format=", "-z", "HEAD", "--not", "--remotes")
    def short(path):
        while len(path) > 500 and "/" in path:path = path.rsplit("/", 1)[0]
        return path
    paths = {short(p) for p in paths}
    # Too many to list exactly means whole folders are being worked on.
    while len(json.dumps(sorted(paths))) > 15_000 or len(paths) > 2000:
        depth = max(p.count("/") for p in paths)
        if not depth:raise ValueError("Too many files are being edited to keep track of")
        paths = {p.rsplit("/", 1)[0] if p.count("/") == depth else p for p in paths}
    bridge.call({"action": "editing", "paths": sorted(paths)})
    return False


def session(bridge, start, sleep=time.sleep, clock=time.monotonic, stopped=lambda: False):
    """Let the VM work until it needs the host. Returns whether anything happened."""
    before = bridge.call({"action": "observe"})
    if not before["running"] and not start()["started"]:return False
    deadline = clock()+SESSION_SECONDS
    while True:
        sleep(POLL_SECONDS)
        now = bridge.call({"action": "observe"})
        # When stopped, the VM session goes on by itself and a later run continues from it.
        if not now["running"] or stopped():return now["progress"] != before["progress"]
        if clock() >= deadline:raise RuntimeError("The VM session is still running; a later run will continue from it")


def cycle(steps, work, note, *, stopped=lambda: False):
    """Alternate host steps and VM work until neither has anything left to do."""
    for _ in range(PASSES):
        progressed = False
        for name, step in steps:
            if stopped():return
            try:progressed |= step()
            except ERRORS as error:note(f"{name}: {error}")  # One stuck step never blocks the others.
        if stopped():return
        try:progressed |= work()
        except ERRORS as error:
            note(f"agents: {error}");return
        if not progressed:return


def save_log(path, text):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:stream.write(text)
    os.replace(temporary, path)


def run(path, *, approve=None, decline=None, stopped=lambda: False):
    from .autonomy import line
    from .correction import MAX_COMMIT_BYTES
    from .merge_broker import Broker, GhMergeTransport, LimaBridge, host_settings, outside_source
    from .publisher import GhTransport, private_directory
    from .revisions import fetch_commits
    from .store import Queue
    outside_source(path)
    raw = json.loads(read_private(path, 32_000))
    if (not isinstance(raw, dict) or set(raw) != {"schema", "broker_config", "publication_state", "checkout", "log"} or type(raw["schema"]) is not int
            or raw["schema"] != 1 or any(not isinstance(raw[k], str) or not Path(raw[k]).is_absolute() for k in set(raw)-{"schema"})):
        raise ValueError("Invalid private autopilot configuration")
    settings, state = host_settings(Path(raw["broker_config"]))
    if settings.get("ready_events") != "push_pull_request_only":raise ValueError("Reviewed ready_events required for unattended drafts")
    folder = private_directory(outside_source(raw["publication_state"]));log = outside_source(raw["log"])
    bridge = LimaBridge(settings);events = settings["ready_events"];notes = []
    with controller_lock(state):
        queue = Queue(state)
        try:
            if approve is not None or decline is not None:
                bridge.call({"action": "decide", "finding": approve if approve is not None else decline, "approve": approve is not None})
            else:
                broker = Broker(queue, settings["enrollment"], bridge, PatientReads(GhMergeTransport()))
                fetch = lambda repository, revisions:fetch_commits(state, repository, revisions, limit=MAX_COMMIT_BYTES)
                checkout = Path(raw["checkout"]);vm_base = lambda:bridge.call({"action": "observe"})["base"]
                failed = [0]
                def update():
                    failed[0] += 1;moved = sync_base(broker, checkout, folder, bridge.accept_base);failed[0] = 0
                    # An update that was only too early, and has now worked, is not a problem to report.
                    if moved:notes[:] = [n for n in notes if not n.startswith("update: ")]
                    return moved
                def agents():
                    # Fixing against outdated code only wastes agent runs. The update step says what is wrong.
                    if remote_base(broker) != vm_base() and not bridge.call({"action": "observe"})["running"]:
                        if failed[0] > 1:raise ValueError("No agent ran, because newer code could not be brought in yet")
                        return True  # Someone pushed a moment ago. The next pass settles what it touched, then brings it in.
                    return session(bridge, bridge.start_session, stopped=stopped)
                cycle([("merge", lambda:integrate(broker, events)),
                       ("publish", lambda:publish(bridge, settings["enrollment"], folder, PatientReads(GhTransport()), lambda:remote_base(broker) != vm_base())),
                       ("update", update), ("tidy", lambda:close_abandoned(broker)), ("branches", lambda:remove_branches(broker)),
                       ("check", lambda:observe_candidate(broker, fetch)), ("editing", lambda:report_editing(bridge, checkout, vm_base()))],
                      agents, notes.append, stopped=stopped)
            text = bridge.call({"action": "changes"})["text"]
            unique = list(dict.fromkeys(line(n, 300) for n in notes))
            if unique:text = text.replace("\n## Changes\n", "\n## Problems in the last run\n\n"+"".join(f"- {n}\n" for n in unique)+"\n## Changes\n", 1)
            save_log(log, text)
        finally:queue.close()
    return {"status": "attention" if notes else "finished", "problems": unique, "log": str(log)}
