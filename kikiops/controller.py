from __future__ import annotations
import json
import time
import subprocess
from .runner import Pause, validate
from .proposal import ProposalOutcome
from .store import controller_lock
from .github import sync

def drain(queue, config, runner, *, watch=False, intake=False, sleep=time.sleep, live=False):
    """Dispatch every eligible task until explicit budget, pause, or queue empty."""
    processed=0
    next_sync=0.0
    with controller_lock(queue.state):
        queue.recover()
        while processed<config.max_jobs:
            if queue.control("paused")=="1":
                return processed,"paused"
            if intake and time.monotonic() >= next_sync:
                try:
                    for project in config.projects.values():
                        sync(queue,project)
                    next_sync=time.monotonic()+config.poll_seconds
                except (RuntimeError,ValueError,OSError,subprocess.SubprocessError):
                    queue.control("pause_reason","GitHub read failed or evidence incomplete; resume after inspection")
                    queue.control("paused","1")
                    queue.event("paused","Intake failed; no automatic retry")
                    return processed,"intake blocked"
            task=queue.claim(config.daily_max_jobs if live else None)
            if task is None:
                if queue.control("paused")=="1":
                    return processed,"paused"
                if watch:
                    sleep(config.poll_seconds)
                    continue
                return processed,"queue exhausted"
            processed+=1
            try:
                if task["project"] not in config.projects or task["role"] not in config.projects[task["project"]].roles:
                    raise ValueError("Task no longer allowlisted")
                report=runner(task)
                if isinstance(report,ProposalOutcome):
                    queue.finish_proposal(task["id"],validate(report.report),report.manifest)
                else:
                    if report.get("status")!="superseded":
                        report=validate(report)
                    queue.finish(task["id"],report["status"],report)
            except Pause as e:
                queue.finish(task["id"],"interrupted",{"summary":str(e)})
                queue.control("pause_reason",str(e))
                queue.control("paused","1")
                return processed,"paused"
            except subprocess.TimeoutExpired:
                queue.finish(task["id"],"interrupted",{"summary":"Execution timed out; explicit retry required."})
                queue.control("pause_reason","Execution timed out")
                queue.control("paused","1")
                return processed,"paused"
            except (KeyboardInterrupt,SystemExit):
                queue.finish(task["id"],"interrupted",{"summary":"Controller stopped by operator"})
                raise
            except Exception as e:
                # Avoid leaking raw stderr, paths, tokens or model content into logs.
                queue.finish(task["id"],"failed",{"summary":f"Task failed validation/execution ({type(e).__name__}); inspect local configuration and evidence."})
                # Move on to unrelated ready tasks.
        queue.control("pause_reason","Configured session job cap reached")
        queue.control("paused","1")
        queue.event("paused","Session job cap reached")
        return processed,"job cap reached"
