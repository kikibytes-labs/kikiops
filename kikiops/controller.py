from __future__ import annotations
import time
import json
import os
import subprocess
from .providers import AgentMayRun
from .runner import Pause, validate
from . import usage
from .autonomy import policy, provider_of
from .config import live_providers_authorized, provider_for
from .proposal import ProposalOutcome
from .store import controller_lock
from .github import sync, IntakeError
from .issues import sync_issues
from .host_security import StorageUnavailable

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

def markers_left(queue):
    return any((queue.state/"validation").glob("active*.json"))

def heal_after_restart(queue, config):
    """Continue without a person if the whole machine restarted since the interrupted step.

    No process survives that, and the engine must confirm it for containers. Controller lock required.
    On the same or an unknown boot, or without a clear answer, the pause stays.
    """
    from .autonomy import record
    from .host_security import boot_id
    from .local_validation import containers_left,markers_of_earlier_boot
    from .validation_queue import project_plan
    pending=queue.control("recovery_pending")=="1"
    if queue.control("operator_paused")=="1" or not pending and not markers_left(queue):return False
    now=boot_id();boots=json.loads(queue.control("recovery_boots") or '[""]') if pending else []
    if not now or any(not boot or boot==now for boot in boots):return False
    try:
        markers=markers_of_earlier_boot(config.state)
        if markers is None or any(containers_left(project_plan(config,p)) for p in config.projects.values() if p.validation_plan):return False
    except (ValueError,OSError,RuntimeError,AttributeError,subprocess.SubprocessError):return False
    for path in markers:path.unlink()
    if pending:queue.resume(acknowledge_recovery=True)
    for project in config.projects.values():
        if project.autonomy_policy:record(queue,project.name,"The machine restarted in the middle of a step. Nothing of it is still running, so KikiOps went on by itself.")
    return True

def still_running(config):
    """What may be left of an interrupted step, in plain words. The caller holds the controller lock, so no session runs."""
    from .local_validation import containers_left
    from .validation_queue import project_plan
    found=[];places=[str(config.state.resolve()),*(str(p.path.resolve()) for p in config.projects.values())]
    try:
        for row in subprocess.run(["ps","-ww","-eo","pid=,uid=,args="],capture_output=True,text=True,timeout=20,check=True).stdout.splitlines():
            _,user,command=row.split(None,2);names={word.rsplit("/",1)[-1] for word in command.split()[:2]}
            if int(user)!=os.getuid():continue
            if names&{"codex","claude"}:found.append("an agent")
            elif "git" in names and any(place in command for place in places):found.append("a Git process")
    except (OSError,ValueError,subprocess.SubprocessError):found.append("perhaps a process, because they could not be listed")
    try:
        if any(containers_left(project_plan(config,p)) for p in config.projects.values() if p.validation_plan):found.append("a container")
    except (OSError,ValueError,RuntimeError,AttributeError,subprocess.SubprocessError):found.append("perhaps a container, because the engine does not answer")
    return list(dict.fromkeys(found))

def check_and_continue(queue, config):
    """The owner asks to go on after an interrupted step. True once nothing of it is proven left, else what may still run."""
    from .autonomy import record
    from .correction import recover_continuations
    recover_continuations(queue,config)
    queue.recover()
    if queue.control("recovery_pending")!="1" and not markers_left(queue):return True
    if found:=still_running(config):return "Still running: "+", ".join(found)+". Try again when it has ended."
    for path in (queue.state/"validation").glob("active*.json"):path.unlink()
    queue.resume(acknowledge_recovery=True)
    for project in config.projects.values():
        if project.autonomy_policy:record(queue,project.name,"You asked to continue after an interrupted step. Nothing of it was still running.")
    return True

def _standing(config):
    """Whether a standing policy runs a project. Its host starts the next session by itself, within the same limits."""
    for project in config.projects.values():
        try:
            if policy(project):return True
        except (ValueError,OSError):continue
    return False

def drain(queue, config, runner, *, watch=False, intake=False, sleep=time.sleep, live=False, background=False,
          local_runner=None,local_only=False,read_usage=None):
    """Dispatch independent ready tasks; background mode uses the durable rolling allowance."""
    if background and (not live or not watch or not config.background_enabled or not live_providers_authorized(config)):
        raise ValueError("Background dispatch requires explicit live and allowance opt-in")
    if local_only and (watch or intake or live or background or not config.local_validation_queue_enabled or local_runner is None):
        raise ValueError("Local-only drain requires explicit local queue opt-in and no model/intake/watch")
    local_limit=config.daily_max_local_jobs if config.local_validation_queue_enabled and local_runner is not None else None
    processed=0;next_sync=0.0;blocked=set()
    stop_reason="controller interrupted"
    def stop(reason):
        nonlocal stop_reason
        stop_reason=reason
        return processed,reason
    # A look at whether a session runs holds the lock for an instant.
    with controller_lock(queue.state,wait=2):
        from .correction import recover_continuations,remove_old_copies
        recover_continuations(queue,config)
        queue.recover()
        heal_after_restart(queue,config)
        # Before any new copy is made, so the space of the old ones is free.
        if local_limit is not None and (live or local_only):remove_old_copies(queue,config)
        if live and queue.control("paused")!="1":
            from .autonomy import retry_interrupted
            retry_interrupted(queue,config)
        queue.heartbeat("starting")
        try:
            while background or processed<config.max_jobs:
                # Between two steps nothing of ours runs, so a marker means that a container may still be there.
                if local_limit is not None and queue.control("paused")!="1" and markers_left(queue):
                    queue.pause("Container cleanup requires verification",recovery=True)
                if queue.control("paused")=="1":
                    return stop("paused")
                if intake and time.monotonic() >= next_sync:
                    queue.heartbeat("intake")
                    try:
                        _,blocked=ingest(queue,config,blocked)
                    except Pause as error:
                        queue.pause(str(error))
                        return stop("intake quota blocked")
                    next_sync=time.monotonic()+config.poll_seconds
                if live and read_usage is not None:
                    try:usage.refresh(queue,config,read_usage)
                    except Pause as error:
                        queue.pause(str(error),recovery=True)
                        return stop("paused")
                if local_limit is not None and (live or local_only):
                    from .correction import advance_continuations,advance_publications,advance_integrations
                    from .autonomy import advance_autonomy
                    advance_continuations(queue,config)
                    advance_publications(queue,config)
                    advance_integrations(queue,config)
                    progressed=live and advance_autonomy(queue,config)
                    remove_old_copies(queue,config)
                    if queue.control("paused")=="1":return stop("paused")
                    # A newly enrolled stage may be ready at once; each stage is enrolled only once.
                    if progressed:continue
                following=queue.next_model_task() if live else None
                usable=following is None or provider_of(queue,config,following) is not None
                task=queue.claim(config.daily_max_jobs if live else None,local_limit=local_limit,model_allowed=not local_only and usable)
                if task is None:
                    if queue.control("paused")=="1":
                        return stop("paused")
                    sources={(p.name,kind) for p,kind,_ in intake_sources(config)} if intake else set()
                    if local_only:
                        return stop("local queue capped" if queue.local_ready_count() else "local queue exhausted")
                    if sources and sources<=blocked:
                        return stop("all intake sources blocked")
                    model_capped=live and queue.usage_count()>=config.daily_max_jobs
                    if model_capped and not watch:
                        return stop("model allowance exhausted")
                    if not usable and not watch:
                        return stop("plan usage low")
                    if queue.local_ready_count() and not sources and not model_capped and usable:
                        return stop("local validation pending approval or capacity")
                    if watch:
                        queue.heartbeat("budget_wait" if model_capped or not usable else "idle")
                        sleep(config.poll_seconds)
                        continue
                    return stop("queue exhausted")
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
                    if live:
                        task["provider"]=provider_of(queue,config,task) or provider_for(config.projects[task["project"]],task["role"])
                        queue.record_provider(task,task["provider"])
                    report=runner(task)
                    if isinstance(report,ProposalOutcome):
                        queue.finish_proposal(task["id"],validate(report.report),report.manifest)
                    else:
                        if report.get("status")!="superseded":
                            if payload.get("kind")=="integration_review":
                                from .integration import validate_review
                                report=validate_review(report)
                            elif payload.get("kind")=="discovery":
                                from .autonomy import validate_discovery
                                report=validate_discovery(report)
                            else:report=validate(report)
                        queue.finish(task["id"],report["status"],report)
                except (Pause,IntakeError,StorageUnavailable) as error:
                    if isinstance(error,IntakeError) and not error.quota:
                        queue.finish(task["id"],"failed",{"summary":"Remote evidence unavailable; inspect privately."})
                        continue
                    reason=str(error)
                    queue.finish(task["id"],"interrupted",{"summary":reason},pause_reason=reason,recovery=isinstance(error,AgentMayRun))
                    return stop("paused")
                except subprocess.TimeoutExpired:
                    if is_local:
                        queue.finish(task["id"],"waiting_owner",{"summary":"Local validation inspection timed out; inspect privately, no automatic retry"})
                        continue
                    queue.finish(task["id"],"interrupted",{"summary":"Execution timed out; explicit retry required."},pause_reason="Execution timed out")
                    return stop("paused")
                except (KeyboardInterrupt,SystemExit):
                    queue.finish(task["id"],"interrupted",{"summary":"Controller stopped by operator"})
                    raise
                except Exception as error:
                    # Never log raw command output, private issue text or model text from exceptions.
                    queue.finish(task["id"],"failed",{"summary":f"Task failed validation/execution ({type(error).__name__}); inspect local configuration and evidence."})
            if local_only:
                return stop("local session job cap reached")
            if not live or not _standing(config):queue.pause("Configured session job cap reached")
            return stop("job cap reached")
        finally:
            queue.heartbeat("stopped",stop_reason)
