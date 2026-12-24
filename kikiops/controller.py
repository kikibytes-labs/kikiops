from __future__ import annotations
import time
import json
import subprocess
from .runner import Pause, validate
from .config import live_providers_authorized, provider_for
from .proposal import ProposalOutcome
from .store import controller_lock
from .github import sync, IntakeError
from .issues import sync_issues

def intake_sources(config):
    for project in config.projects.values():
        if project.repository and "reviewer" in project.roles:
            yield project,"pr",sync
        if project.repository and project.issue_label:
            yield project,"issue",sync_issues

def ingest(queue,config,blocked=None):
    """Isolate unavailable sources; never retry an error within this controller slot."""
    if blocked is None:blocked=set()
    count=0
    for project,kind,reader in intake_sources(config):
        token=(project.name,kind)
        if token in blocked:
            continue
        control_key=f"intake:{project.name}:{kind}"
        try:
            count+=reader(queue,project)
            if queue.control(control_key)=="blocked":
                queue.event("intake_recovered",f"{project.name} {kind} intake available")
            queue.control(control_key,"ok")
        except (RuntimeError,ValueError,OSError,subprocess.SubprocessError) as error:
            if isinstance(error,IntakeError) and error.quota:
                raise Pause("GitHub read quota/rate limit; no automatic retry") from None
            blocked.add(token)
            if queue.control(control_key)!="blocked":
                queue.event("intake_blocked",f"{project.name} {kind} intake blocked; inspect configuration/evidence.")
            queue.control(control_key,"blocked")
    return count,blocked

def drain(queue, config, runner, *, watch=False, intake=False, sleep=time.sleep, live=False, background=False,
          local_runner=None,local_only=False):
    """Dispatch independent ready tasks; background mode uses the durable rolling allowance."""
    if background and (not live or not watch or not config.background_enabled or not live_providers_authorized(config)):
        raise ValueError("Background dispatch requires explicit live and allowance opt-in")
    if local_only and (watch or intake or live or background or not config.local_validation_queue_enabled or local_runner is None):
        raise ValueError("Local-only drain requires explicit local queue opt-in and no model/intake/watch")
    local_limit=config.daily_max_local_jobs if config.local_validation_queue_enabled and local_runner is not None else None
    processed=0;next_sync=0.0;blocked=set()
    with controller_lock(queue.state):
        queue.recover()
        queue.heartbeat("starting")
        try:
            while background or processed<config.max_jobs:
                if queue.control("paused")=="1":
                    return processed,"paused"
                if background and queue.usage_count() >= config.daily_max_jobs:
                    queue.control("pause_reason","Rolling 24-hour dispatch cap reached")
                    queue.control("paused","1")
                    queue.event("paused","Rolling 24-hour dispatch cap reached")
                    return processed,"paused"
                if intake and time.monotonic() >= next_sync:
                    queue.heartbeat("intake")
                    try:
                        _,blocked=ingest(queue,config,blocked)
                    except Pause as error:
                        queue.control("pause_reason",str(error));queue.control("paused","1")
                        queue.event("paused",str(error))
                        return processed,"intake quota blocked"
                    next_sync=time.monotonic()+config.poll_seconds
                task=queue.claim(config.daily_max_jobs if live else None,local_limit=local_limit,model_allowed=not local_only)
                if task is None:
                    if queue.control("paused")=="1":
                        return processed,"paused"
                    sources={(p.name,kind) for p,kind,_ in intake_sources(config)} if intake else set()
                    if local_only:
                        return processed,"local queue capped" if queue.local_ready_count() else "local queue exhausted"
                    if sources and sources<=blocked:
                        return processed,"all intake sources blocked"
                    if queue.local_ready_count() and not sources:
                        return processed,"local validation pending approval or capacity"
                    if watch:
                        queue.heartbeat("idle")
                        sleep(config.poll_seconds)
                        continue
                    return processed,"queue exhausted"
                processed+=1
                queue.heartbeat("dispatching")
                is_local=False
                try:
                    payload=json.loads(task["payload"])
                    is_local=isinstance(payload,dict) and payload.get("kind")=="local_validation"
                    if task["project"] not in config.projects or task["role"] not in config.projects[task["project"]].roles:
                        raise ValueError("Task no longer allowlisted")
                    if is_local:
                        if local_limit is None:raise ValueError("Local validation not enabled")
                        queue.finish_local_validation(task["id"],local_runner(task))
                        continue
                    if live:queue.event("provider_selected",provider_for(config.projects[task["project"]],task["role"]),task["id"])
                    report=runner(task)
                    if isinstance(report,ProposalOutcome):
                        queue.finish_proposal(task["id"],validate(report.report),report.manifest)
                    else:
                        if report.get("status")!="superseded":
                            report=validate(report)
                        queue.finish(task["id"],report["status"],report)
                except (Pause,IntakeError) as error:
                    if isinstance(error,IntakeError) and not error.quota:
                        queue.finish(task["id"],"failed",{"summary":"Remote evidence unavailable; inspect privately."})
                        continue
                    reason=str(error)
                    queue.finish(task["id"],"interrupted",{"summary":reason})
                    queue.control("pause_reason",reason);queue.control("paused","1")
                    return processed,"paused"
                except subprocess.TimeoutExpired:
                    if is_local:
                        queue.finish(task["id"],"waiting_owner",{"summary":"Local validation inspection timed out; inspect privately, no automatic retry"})
                        continue
                    queue.finish(task["id"],"interrupted",{"summary":"Execution timed out; explicit retry required."})
                    queue.control("pause_reason","Execution timed out");queue.control("paused","1")
                    return processed,"paused"
                except (KeyboardInterrupt,SystemExit):
                    queue.finish(task["id"],"interrupted",{"summary":"Controller stopped by operator"})
                    raise
                except Exception as error:
                    # Never log raw command output, private issue text or model text from exceptions.
                    queue.finish(task["id"],"failed",{"summary":f"Task failed validation/execution ({type(error).__name__}); inspect local configuration and evidence."})
            if local_only:
                return processed,"local session job cap reached"
            queue.control("pause_reason","Configured session job cap reached")
            queue.control("paused","1")
            queue.event("paused","Session job cap reached")
            return processed,"job cap reached"
        finally:
            queue.heartbeat("stopped")
