from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import shutil
import subprocess
import signal
import tempfile
from . import usage
from .config import Config, Project, ROLES, load, provider_for, provider_authorized, live_providers_authorized
from .controller import drain, ingest
from .dashboard import serve
from .service import save_plan
from .runner import demo_runner, run_analysis, git, current_base, auth_check, Pause
from .proposal import check_scope, read_scoped, load_verified
from .store import Queue, controller_lock
from .publisher import prepare_bundle, save_bundle, publish_from_files
from .local_validation import private_plan_file, run_local
from .review_evidence import assess
from .validation_queue import enqueue_validation, execute_queued
from .remote_policy import inspect as inspect_remote_policy
from .merge_readiness import assess as assess_merge_readiness
from .host_security import observe as observe_host
from .providers import claude_auth_check, claude_flags_available, codex_usage

def stop_signal(signum, frame):
    raise KeyboardInterrupt

def parser():
    p=argparse.ArgumentParser(prog="kikiops")
    p.add_argument("--config",default="~/.config/kikiops/config.json")
    sub=p.add_subparsers(dest="command",required=True)
    broker=sub.add_parser("integrate-host",help="Process one enrolled VM operation through the private Mac merge journal")
    broker.add_argument("--broker-config",type=Path,required=True)
    broker.add_argument("--cancel",help="Explicitly cancel one confirmed unsent host claim; sent operations cannot be cancelled")
    broker.add_argument("--mark-ready",metavar="OPERATION",help="Deliberately move one claimed, reviewed draft PR to ready; never merges")
    auto=sub.add_parser("autopilot",help="Mac: run one engineering cycle under the standing rules, then update the readable log")
    auto.add_argument("--autopilot-config",type=Path,required=True)
    answer=auto.add_mutually_exclusive_group()
    answer.add_argument("--approve",type=int,metavar="FINDING",help="Approve one finding that was held for you")
    answer.add_argument("--decline",type=int,metavar="FINDING",help="Decline one finding that was held for you")
    started=sub.add_parser("autopilot-session",help="VM: start one detached live session for the Mac")
    started.add_argument("project")
    moved=sub.add_parser("accept-base",help="VM: verify and fast-forward the managed base from a bounded pack on stdin")
    moved.add_argument("project");moved.add_argument("--from",dest="old",required=True);moved.add_argument("--to",dest="new",required=True)
    sub.add_parser("changes",help="Print the plain-English change log")
    bridge=sub.add_parser("integration-bridge",help="Fixed bounded local JSON protocol for the enrolled host broker")
    bridge.add_argument("project")
    review=sub.add_parser("queue-integration-review",help="Queue independent exact-candidate review after full local validation")
    review.add_argument("project");review.add_argument("author_task",type=int)
    review.add_argument("--pr",type=int,required=True);review.add_argument("--head",required=True)
    review.add_argument("--base",required=True);review.add_argument("--candidate",required=True)
    export=sub.add_parser("prepare-integration",help="Prepare an immutable reviewed operation under the reserved final slot")
    export.add_argument("project");export.add_argument("ticket",type=int)
    export.add_argument("--revision",type=int,required=True);export.add_argument("--review-task",type=int,required=True)
    doctor=sub.add_parser("doctor",help="Check local tools without a model call")
    doctor.add_argument("--check-login",action="store_true",help="Explicitly check Codex login status (no model invocation)")
    doctor.add_argument("--check-claude-login",action="store_true",help="Explicitly check Claude subscription login mode (no model invocation)")
    sub.add_parser("provider-plan",help="Inspect configured project/role agent mappings without calling any agent")
    sub.add_parser("project-policy-plan",help="Inspect project maintenance and defect proposal policy without model calls")
    screen=sub.add_parser("screen-snapshot",help="Redacted exact-source credential inventory; no model, fetch or approval")
    screen.add_argument("project");screen.add_argument("head")
    dep=sub.add_parser("dependency-plan",help="Read-only exact local dependency scope inventory; no upgrade or model calls")
    dep.add_argument("project");dep.add_argument("head");dep.add_argument("--base")
    dr=sub.add_parser("dependency-review-plan",help="Bind an existing local dependency candidate to full diff and local base; no agent calls")
    dr.add_argument("project");dr.add_argument("head");dr.add_argument("--base",required=True)
    dq=sub.add_parser("queue-dependency-review",help="Queue exact owner-approved local dependency review; no model calls")
    dq.add_argument("project");dq.add_argument("head");dq.add_argument("--base",required=True)
    dq.add_argument("--approve-digest",required=True);dq.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2")
    host=sub.add_parser("host-check",help="Read only local security metadata, no credentials or remote requests")
    host.add_argument("--state",type=Path,default=Path("~/.local/state/kikiops"),help="Explicit intended state directory; does not load config contents")
    host.add_argument("--check-filevault",action="store_true",help="Read macOS boot FileVault status only")
    pilot=sub.add_parser("pilot",help="Simulate offline, prepare disabled fixture, or explicitly run one bounded host pilot")
    pilot_mode=pilot.add_mutually_exclusive_group()
    pilot_mode.add_argument("--prepare",type=Path,help="Create new disabled local host pilot in a private directory")
    pilot_mode.add_argument("--run-prepared",type=Path,help="Explicitly dispatch only two prepared synthetic tasks once")
    pilot.add_argument("--provider",choices=["mixed","codex","claude"],help="Provider routing for --prepare (default mixed); required explicit matching route for --run-prepared")
    pilot.add_argument("--acknowledge-existing-subscription",action="store_true")
    pilot.add_argument("--acknowledge-no-paid-overage",action="store_true")
    pilot.add_argument("--acknowledge-isolated-host",action="store_true")
    d=sub.add_parser("demo",help="Exercise isolated simulated queue, no AI or GitHub calls")
    d.add_argument("--state",default="~/.local/state/kikiops-demo")
    d.add_argument("--serve",action="store_true")
    d.add_argument("--port",type=int,default=8787)
    a=sub.add_parser("add",help="Queue a read-only analysis of current committed HEAD")
    a.add_argument("project");a.add_argument("role",choices=ROLES);a.add_argument("title")
    a.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2")
    ptask=sub.add_parser("propose",help="Queue a scoped patch proposal against the local base")
    ptask.add_argument("project");ptask.add_argument("role",choices=[r for r in ROLES if r!="reviewer"])
    ptask.add_argument("title");ptask.add_argument("--file",action="append",required=True)
    ptask.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2")
    defect=sub.add_parser("propose-defect",help="Explicit owner-scoped defect proposal; never publication")
    defect.add_argument("project");defect.add_argument("role",choices=[r for r in ROLES if r!="reviewer"])
    defect.add_argument("title");defect.add_argument("--file",action="append",required=True)
    defect.add_argument("--base",required=True,help="Exact current local target SHA")
    defect.add_argument("--evidence",type=Path,required=True,help="Private evidence JSON file")
    defect.add_argument("--acknowledge-defect-proposal",action="store_true",required=True)
    defect.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2")
    correction=sub.add_parser("prepare-correction",help="Preview or explicitly prepare private regression/correction commits; no tests or publication")
    correction.add_argument("project");correction.add_argument("author_task",type=int)
    correction.add_argument("--regression-file",action="append",required=True)
    correction.add_argument("--max-object-mb",type=int,default=1024)
    correction.add_argument("--execute",action="store_true")
    correction.add_argument("--approve-digest")
    for command in ("finding-correction-plan","enroll-finding-correction"):
        fix=sub.add_parser(command,help="Bind one recorded finding to an operator-chosen correction scope; no model, test or remote writes")
        fix.add_argument("project");fix.add_argument("source_task",type=int);fix.add_argument("finding",type=int,help="1-based position in the recorded findings")
        fix.add_argument("role",choices=[r for r in ROLES if r!="reviewer"]);fix.add_argument("title",help="Operator-written title; never copied from the finding")
        fix.add_argument("--file",action="append",required=True);fix.add_argument("--regression-file",action="append",required=True)
        fix.add_argument("--base",required=True,help="Exact current local target SHA")
        fix.add_argument("--evidence",type=Path,required=True,help="Private operator evidence JSON file")
        fix.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2");fix.add_argument("--max-object-mb",type=int,default=1024)
        if command=="enroll-finding-correction":fix.add_argument("--approve-digest",required=True)
    for command in ("correction-continuation-plan","enroll-correction-continuation"):
        continuation=sub.add_parser(command,help="Approve one durable correction-to-local-validation handoff; no publication")
        continuation.add_argument("project");continuation.add_argument("author_task",type=int)
        continuation.add_argument("--regression-file",action="append",required=True)
        continuation.add_argument("--max-object-mb",type=int,default=1024)
        if command=="enroll-correction-continuation":continuation.add_argument("--approve-digest",required=True)
    for command in ("publication-continuation-plan","enroll-publication-continuation"):
        publication=sub.add_parser(command,help="Explicit defect publication outbox enrollment; no remote writes")
        publication.add_argument("author_task",type=int)
        publication.add_argument("--regression-check",required=True)
        publication.add_argument("--assertion-marker",required=True)
        if command=="enroll-publication-continuation":publication.add_argument("--approve-digest",required=True)
    publication=sub.add_parser("export-publication",help="Recheck an enrolled private outbox entry for the operator-side publisher")
    publication.add_argument("author_task",type=int)
    for command in ("correction-validation-plan","queue-correction-validation"):
        candidate=sub.add_parser(command,help="Preview or queue approved validation of an existing private correction candidate")
        candidate.add_argument("project");candidate.add_argument("author_task",type=int)
        candidate.add_argument("--regression-file",action="append",required=True)
        candidate.add_argument("--preparation-digest",required=True)
        candidate.add_argument("--variant",choices=["regression","correction"],required=True)
        candidate.add_argument("--max-object-mb",type=int,default=1024)
        if command=="queue-correction-validation":
            candidate.add_argument("--approve-plan-digest",required=True)
            candidate.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P1")
    for command in ("integration-continuation-plan","enroll-integration-continuation"):
        integrate=sub.add_parser(command,help="Approve one published correction for the final integration lane; no remote writes")
        integrate.add_argument("author_task",type=int);integrate.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P1")
        if command=="enroll-integration-continuation":integrate.add_argument("--approve-digest",required=True)
    show=sub.add_parser("patch",help="Print exact verified local patch; no apply or publication")
    show.add_argument("task",type=int)
    draft=sub.add_parser("draft-plan",help="Prepare a private local exact-diff draft plan; no remote writes")
    draft.add_argument("task",type=int)
    draft.add_argument("--no-hosted-ci",action="store_true",help="Bind exact workflows for separately reviewed skip-CI publication")
    pub=sub.add_parser("publish-draft",help="Operator-only draft publication to an allowlisted private repo")
    pub.add_argument("bundle",type=Path);pub.add_argument("--publisher-config",type=Path,required=True)
    pub.add_argument("--approve-digest",required=True)
    spending=pub.add_mutually_exclusive_group(required=True)
    spending.add_argument("--acknowledge-ci-cost",action="store_true")
    spending.add_argument("--no-hosted-ci",action="store_true")
    hostpub=sub.add_parser("publish-enrolled",help="Host-only publication of one explicitly enrolled, validated correction")
    hostpub.add_argument("host_config",type=Path)
    sub.add_parser("sync",help="Ingest current GitHub PR and opted-in issue evidence without mutations")
    sub.add_parser("service-plan",help="Generate (do not install or start) a macOS LaunchAgent")
    run=sub.add_parser("run",help="Run queued live analysis only when explicitly enabled")
    run.add_argument("--live",action="store_true",required=True);run.add_argument("--watch",action="store_true")
    run.add_argument("--sync",action="store_true",help="Read GitHub periodically while running")
    run.add_argument("--background",action="store_true",help="Use approved background mode; rolling 24-hour cap instead of one-shot cap")
    local=sub.add_parser("validate-local",help="Plan or explicitly run isolated local validation; no GitHub Actions")
    local.add_argument("project")
    local.add_argument("--plan",type=Path,required=True)
    local.add_argument("--candidate",required=True,help="Exact already-present candidate commit SHA")
    local.add_argument("--base",help="Exact already-present base commit SHA")
    mode=local.add_mutually_exclusive_group()
    mode.add_argument("--execute",action="store_true",help="Explicitly start approved local container checks")
    mode.add_argument("--evidence-only",action="store_true",help="Inspect current exact cached evidence; never run checks")
    local.add_argument("--targeted",action="store_true",help="Request conservative change-aware selection; default is full plan")
    local.add_argument("--retry-failed",action="store_true",help="Explicitly retry previous failed/blocked/interrupted receipts after inspecting cleanup")
    handoff=sub.add_parser("review-evidence",help="Read fresh PR metadata and existing exact local evidence; never execute tests or merge")
    handoff.add_argument("project")
    handoff.add_argument("pr",type=int)
    handoff.add_argument("--plan",type=Path,required=True)
    qlocal=sub.add_parser("queue-validation",help="Owner-approve one exact local validation candidate and plan")
    qlocal.add_argument("project")
    qlocal.add_argument("--candidate",required=True)
    qlocal.add_argument("--base")
    qlocal.add_argument("--approve-plan-digest",required=True,help="Exact digest from private plan preview")
    qlocal.add_argument("--targeted",action="store_true")
    qlocal.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P1")
    qlocal.add_argument("--review-task",type=int,help="Optionally link one existing exact PR review for wake on full evidence")
    qrun=sub.add_parser("run-validation-queue",help="Execute only previously approved local tasks; no model or GitHub intake")
    qrun.add_argument("--execute",required=True,action="store_true")
    policy=sub.add_parser("remote-check-evidence",help="Read actual named branch check requirements and exact candidate statuses; no hosted execution")
    policy.add_argument("project")
    policy.add_argument("pr",type=int)
    policy.add_argument("--candidate",choices=["merge","head"],default="merge",help="Default requires reported test merge commit and exact parents; head is diagnosis only")
    gate=sub.add_parser("merge-readiness",help="Read exact local and remote merge evidence plus GitHub account review provenance; never merge")
    gate.add_argument("project");gate.add_argument("pr",type=int)
    gate.add_argument("--plan",type=Path,required=True)
    gate.add_argument("--policy",type=Path,required=True)
    gate.add_argument("--ticket",type=int,required=True)
    gate.add_argument("--revision",type=int,required=True)
    train=sub.add_parser("merge-train",help="Coordinate one final integration reservation per repository/target; no remote writes")
    train.add_argument("project")
    actions=train.add_subparsers(dest="train_action",required=True)
    actions.add_parser("status",help="Read private local queue without GitHub calls")
    actions.add_parser("inspect",help="Explicitly observe the active reservation and current remote metadata")
    history=actions.add_parser("evidence",help="Read the last 20 historical assessments; never current merge permission")
    history.add_argument("ticket",type=int)
    join=actions.add_parser("enqueue",help="Queue an existing open PR prepared for final validation")
    join.add_argument("pr",type=int);join.add_argument("--head",required=True)
    join.add_argument("--priority",choices=["P0","P1","P2","P3"],default="P2")
    join.add_argument("--acknowledge-preflight",action="store_true",required=True)
    actions.add_parser("reserve",help="Reserve next eligible ticket by priority then FIFO")
    rebind=actions.add_parser("rebind",help="Pin a refreshed head/base under the existing reservation")
    rebind.add_argument("ticket",type=int);rebind.add_argument("--revision",type=int,required=True)
    rebind.add_argument("--head",required=True);rebind.add_argument("--base",required=True)
    rebind.add_argument("--acknowledge-invalidated-evidence",action="store_true",required=True)
    release=actions.add_parser("release",help="Record explicit disposition and free reservation; never merge")
    release.add_argument("ticket",type=int);release.add_argument("--revision",type=int,required=True)
    release.add_argument("--outcome",choices=["merged","deferred","withdrawn","failed","preempted"],required=True)
    sub.add_parser("status")
    report=sub.add_parser("report",help="Explicitly show a private stored task report in the local terminal")
    report.add_argument("task",type=int)
    sub.add_parser("pause")
    resume=sub.add_parser("resume");resume.add_argument("--acknowledge-recovery",action="store_true",help="Only after verifying abandoned workers and containers have stopped")
    r=sub.add_parser("retry");r.add_argument("task",type=int)
    w=sub.add_parser("withdraw-proposal",help="Keep the patch and review history, and cancel unresolved proposal/review; no remote action");w.add_argument("task",type=int)
    s=sub.add_parser("dashboard");s.add_argument("--port",type=int,default=8787)
    s.add_argument("--autopilot-config",type=Path,help="Mac controls for the existing enrolled VM")
    s.add_argument("--open",action="store_true",help="Open the loopback page in your browser")
    return p

def demo(args):
    state=Path(args.state).expanduser().resolve()
    if state.name!="kikiops-demo":
        raise ValueError("Demo state directory must be named kikiops-demo")
    cfg=Config(state,{"sample":Project("sample",Path("/nonexistent"),None,"main",ROLES)},8,60,10,False)
    q=Queue(state)
    try:
        if q.db.execute("SELECT count(*) FROM tasks WHERE project!='sample' OR json_extract(payload,'$.kind')!='demo'").fetchone()[0]:
            raise ValueError("Demo requires dedicated fixture-only state")
        if (q.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_train'").fetchone()
                and q.db.execute("SELECT 1 FROM merge_train LIMIT 1").fetchone()):
            raise ValueError("Demo requires dedicated fixture-only state; integration history is present")
        for role,key,priority,title,status in [
            ("reviewer","one","P0","Review critical regression evidence","waiting_ci"),
            ("correctness","two","P1","Inspect failing lifecycle invariant","complete"),
            ("maintenance","three","P2","Review scoped maintenance suggestion","waiting_owner"),
            ("performance","four","P2","Assess measured hotspot","complete"),
            ("reviewer","five","P2","Review independent change","complete")]:
            q.enqueue("sample",role,key,priority,title,{"kind":"demo","demo_status":status})
        n,why=drain(q,cfg,demo_runner)
        print(json.dumps({"simulated_jobs":n,"stop_reason":why,"counts":q.snapshot()["counts"]},indent=2))
    finally:q.close()
    if args.serve:serve(state,args.port)
    return 0

def doctor(args):
    report={"python_supported":sys.version_info>=(3,12),"git_present":bool(shutil.which("git")),
            "gh_present":bool(shutil.which("gh")),"codex_present":bool(shutil.which("codex")),"claude_present":bool(shutil.which("claude")),
            "docker_cli_present":bool(shutil.which("docker")),"local_container_engine":"not checked",
            "chatgpt_login":"not checked","model_calls":0,"live_billing_entitlement":"not verified"}
    if report["codex_present"]:
        try:
            p=subprocess.run(["codex","exec","--help"],capture_output=True,text=True,timeout=15,check=False)
            report["codex_required_flags"]=p.returncode==0 and all(flag in p.stdout for flag in ("--output-schema","--output-last-message","--ignore-user-config","--sandbox","--ephemeral"))
        except (OSError,subprocess.TimeoutExpired):
            report["codex_required_flags"]=False
    if report["claude_present"] or args.check_claude_login:
        with tempfile.TemporaryDirectory(prefix="kikiops-agent-doctor-") as root:
            if report["claude_present"]:report["claude_restricted_flags"]=claude_flags_available(cwd=root)
            if args.check_claude_login:
                try:claude_auth_check(cwd=root);report["claude_login"]="verified subscription login mode only"
                except Pause:report["claude_login"]="not verified; do not run live"
    if args.check_login:
        try:auth_check();report["chatgpt_login"]="verified login mode only"
        except Pause:report["chatgpt_login"]="not verified; do not run live"
    print(json.dumps(report,indent=2))
    return 0

def main(argv=None):
    os.umask(0o077)
    a=parser().parse_args(argv)
    try:
        if a.command=="dashboard" and a.autopilot_config:
            serve(None,a.port,autopilot=a.autopilot_config.expanduser(),open_browser=a.open)
            return 0
        if a.command=="autopilot":
            from .autopilot import run as autopilot
            print(json.dumps(autopilot(a.autopilot_config,approve=a.approve,decline=a.decline),indent=2));return 0
        if a.command=="integrate-host":
            from .merge_broker import run_host
            if a.cancel is not None and a.mark_ready is not None:raise ValueError("Choose one host operation")
            print(json.dumps(run_host(a.broker_config,cancel=a.cancel,mark_ready=a.mark_ready)))
            return 0
        if a.command=="pilot":
            from .pilot import run, run_prepared
            flags=(a.acknowledge_existing_subscription,a.acknowledge_no_paid_overage,a.acknowledge_isolated_host)
            if a.run_prepared is not None:
                if a.provider is None:raise ValueError("--run-prepared requires an explicit matching --provider")
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:report=run_prepared(a.run_prepared,provider=a.provider,existing_subscription=flags[0],no_paid_overage=flags[1],isolated_host=flags[2])
                finally:signal.signal(signal.SIGTERM,previous)
                print(json.dumps(report,indent=2));return 0 if report["status"]=="reports_received" else 1
            if any(flags) or (a.provider is not None and a.prepare is None):
                raise ValueError("Acknowledgments only apply to --run-prepared; provider selection only to --prepare or --run-prepared")
            print(json.dumps(run(a.prepare,provider=a.provider or "mixed"),indent=2));return 0
        if a.command=="publish-enrolled":
            from .publisher import run_enrolled
            print(json.dumps(run_enrolled(a.host_config),sort_keys=True))
            return 0
        if a.command=="demo":return demo(a)
        if a.command=="doctor":return doctor(a)
        if a.command=="host-check":
            report=observe_host(a.state,check_filevault=a.check_filevault,config=a.config,
                                tools=("git","gh","codex","claude","docker"),database="queue.sqlite",
                                sidecars=("queue.sqlite-wal","queue.sqlite-shm","queue.sqlite-journal"),
                                source_root=Path(__file__).resolve().parent.parent)
            print(json.dumps(report,indent=2));return 0 if report["storage_permissions"]!="unsafe_private_storage" and not report["operator_config"].startswith("unsafe") else 1
        if a.command=="publish-draft":
            receipt=publish_from_files(a.publisher_config,a.bundle,a.approve_digest,a.acknowledge_ci_cost,no_hosted_ci=a.no_hosted_ci)
            print(json.dumps(receipt,indent=2));return 0
        cfg=load(Path(a.config).expanduser())
        if a.command=="screen-snapshot":
            from .runner import screen_snapshot
            project=cfg.projects.get(a.project)
            if not project:raise ValueError("Project not allowlisted")
            report=screen_snapshot(project,a.head)
            print(json.dumps(report,indent=2));return 0 if report["status"]=="clear" else 1
        if a.command in ("dependency-plan","dependency-review-plan"):
            from .dependencies import inventory,review_plan
            project=cfg.projects.get(a.project)
            if not project:raise ValueError("Project not allowlisted")
            try:report=inventory(project,a.head,a.base) if a.command=="dependency-plan" else review_plan(project,a.head,a.base)[0]
            except subprocess.TimeoutExpired:raise ValueError("Local dependency inventory timed out; no scope certified") from None
            print(json.dumps(report,indent=2));return 0
        if a.command=="project-policy-plan":
            print(json.dumps({"projects":[{"project":p.name,"defect_policy":p.defect_policy,
                    "live_proposals":cfg.live_proposals,"defect_publication_authorized":False}
                    for p in cfg.projects.values()],"model_calls":0},indent=2));return 0
        if a.command=="provider-plan":
            rows=[{"project":project.name,"role":role,"provider":name,"model":cfg.providers[name].model if name in cfg.providers else None,"operator_opt_in":provider_authorized(cfg,name)}
                  for project in cfg.projects.values() for role in project.roles for name in [provider_for(project,role)]]
            print(json.dumps({"assignments":rows,"no_automatic_fallback":True,"model_calls":0,"live_host_verified":False},indent=2));return 0
        if a.command in ("validate-local","review-evidence","merge-readiness"):
            project=cfg.projects.get(a.project)
            if not project:raise ValueError("Project not allowlisted")
            path=a.plan.expanduser().resolve()
            if any(path==p.path or p.path in path.parents for p in cfg.projects.values()):
                raise ValueError("Validation plan cannot live in a managed repository")
            plan=private_plan_file(a.plan,project,cfg.state)
            previous=signal.signal(signal.SIGTERM,stop_signal)
            try:
                if a.command=="merge-readiness":
                    policy_path=a.policy.expanduser().resolve()
                    if any(policy_path==p.path or p.path in policy_path.parents for p in cfg.projects.values()):
                        raise ValueError("Private policy cannot live in a managed repository")
                    policy=private_plan_file(a.policy,project,cfg.state)
                    from . import merge_train
                    q=Queue(cfg.state)
                    try:
                        q.db.executescript(merge_train.SCHEMA)
                        active=merge_train.ticket(q,project,a.ticket)
                        if active["pr"]!=a.pr:raise ValueError("Integration ticket belongs to another PR")
                        report=merge_train.assess_reserved(q,project,a.ticket,a.revision,
                            lambda p,n:assess_merge_readiness(p,cfg.state,plan,policy,n))
                    finally:q.close()
                    print(json.dumps(report,indent=2))
                    return 0 if report["status"]=="manual_review_required" else 1
                if a.command=="review-evidence":
                    report=assess(project,cfg.state,plan,a.pr)
                    print(json.dumps(report,indent=2))
                    return 0 if report["local_evidence_current"] and report["head_includes_current_base"] else 1
                report=run_local(project,cfg.state,plan,a.candidate,a.base,targeted=a.targeted,
                                 execute=a.execute,retry_failed=a.retry_failed,evidence_only=a.evidence_only)
            except subprocess.TimeoutExpired:
                raise ValueError("Local Git or executor inspection timed out; no validation certified") from None
            finally:
                signal.signal(signal.SIGTERM,previous)
            print(json.dumps(report,indent=2))
            return 0 if report["status"] in ("planned","full_passed","targeted_passed") else 1
        if a.command=="remote-check-evidence":
            project=cfg.projects.get(a.project)
            if not project:raise ValueError("Project not allowlisted")
            report=inspect_remote_policy(project,a.pr,candidate_kind=a.candidate)
            print(json.dumps(report,indent=2))
            return 0 if (report["status"]=="review_only" and report["test_merge_parents_verified"] and
                         report["named_status_check_evidence"] in ("observed_named_checks_passed","no_requirements_observed")) else 1
        q=Queue(cfg.state)
        try:
            if a.command=="merge-train":
                from . import merge_train
                project=cfg.projects.get(a.project)
                if not project:raise ValueError("Project not allowlisted")
                merge_train.lane(project)
                q.db.executescript(merge_train.SCHEMA)
                action=a.train_action
                if action=="status":report=merge_train.list_train(q,project)
                elif action=="inspect":report=merge_train.inspect_slot(q,project)
                elif action=="evidence":report=merge_train.evidence_history(q,project,a.ticket)
                elif action=="enqueue":report=merge_train.enqueue(q,project,a.pr,a.head,a.priority,
                    preflight_acknowledged=a.acknowledge_preflight)
                elif action=="reserve":report=merge_train.reserve(q,project)
                elif action=="rebind":report=merge_train.rebind(q,project,a.ticket,a.revision,a.head,a.base,
                    acknowledge_invalidated=a.acknowledge_invalidated_evidence)
                elif action=="release":report=merge_train.release(q,project,a.ticket,a.revision,a.outcome)
                print(json.dumps(report,indent=2));return 0
            elif a.command=="status":
                s=q.snapshot()
                print(json.dumps({"paused":s["paused"],"pause_reason":s["pause_reason"],"counts":s["counts"],"dispatches_last_24h":s["dispatches_last_24h"],"local_dispatches_last_24h":s["local_dispatches_last_24h"],"controller_state":s["controller_state"],"controller_observed_at":s["controller_observed_at"],"controller_stop_reason":s["controller_stop_reason"],"recovery_pending":s["recovery_pending"],
                                  "tasks":[{k:t[k] for k in ("id","project","role","title","severity","status")} for t in s["tasks"]]},indent=2))
            elif a.command=="report":
                row=q.db.execute("SELECT result FROM tasks WHERE id=?",(a.task,)).fetchone()
                if row is None or row["result"] is None:raise ValueError("No stored report for this task")
                print(json.dumps(json.loads(row["result"]),indent=2))
            elif a.command=="queue-dependency-review":
                from .dependencies import enqueue_review
                project=cfg.projects.get(a.project)
                if not project:raise ValueError("Project not allowlisted")
                try:i,new=enqueue_review(q,project,a.head,a.base,a.approve_digest,a.priority)
                except subprocess.TimeoutExpired:raise ValueError("Dependency evidence timed out; no approval queued") from None
                print(f"Local dependency review {i}: {'queued' if new else 'already recorded'}; no model calls")
            elif a.command=="queue-validation":
                i,new=enqueue_validation(q,cfg,a.project,a.candidate,a.base,a.approve_plan_digest,
                                         targeted=a.targeted,review_task=a.review_task,priority=a.priority)
                print(f"Local validation task {i}: {'queued' if new else 'already recorded'}; no tests started")
            elif a.command=="run-validation-queue":
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    n,why=drain(q,cfg,None,local_runner=lambda t:execute_queued(t,cfg),local_only=True)
                finally:
                    signal.signal(signal.SIGTERM,previous)
                print(f"Dispatched {n} local task(s); {why}; no model calls")
            elif a.command=="add":
                project=cfg.projects.get(a.project)
                if not project or a.role not in project.roles:
                    raise ValueError("Project/role not allowlisted")
                head=git(project.path,"rev-parse","HEAD").decode().strip()
                key="manual:"+hashlib.sha256(json.dumps([a.role,head,a.title]).encode()).hexdigest()
                i,new=q.enqueue(a.project,a.role,key,a.priority,a.title,{"kind":"manual","head":head})
                print(f"Task {i}: {'queued' if new else 'already recorded'}")
            elif a.command=="propose-defect":
                from .defects import approval,load_evidence
                project=cfg.projects.get(a.project)
                if (not project or a.role not in project.roles or "reviewer" not in project.roles
                        or project.defect_policy!="evidence_backed_proposals" or not cfg.live_proposals):
                    raise ValueError("Explicit project defect policy, live proposals and separate role required")
                paths=check_scope(a.file);head=current_base(project)
                if head!=a.base:raise ValueError("Exact current local base required")
                read_scoped(project,head,paths,git)
                approved=approval(project.name,a.role,head,paths,load_evidence(a.evidence,cfg))
                key="defect-proposal:"+approved["approval_sha256"]
                i,new=q.enqueue(project.name,a.role,key,a.priority,a.title,
                                {"kind":"defect_proposal","head":head,"paths":paths,"defect":approved})
                print(f"Defect proposal {i}: {'queued' if new else 'already recorded'}; no model or publication")
            elif a.command=="propose":
                project=cfg.projects.get(a.project)
                if not project or a.role not in project.roles or "reviewer" not in project.roles:
                    raise ValueError("Project must allow implementation and reviewer roles")
                if not cfg.live_proposals:
                    raise ValueError("Enable live_proposals explicitly before queueing patch work")
                paths=check_scope(a.file);head=current_base(project)
                read_scoped(project,head,paths,git)
                key="proposal:"+hashlib.sha256(json.dumps([a.role,head,a.title,paths]).encode()).hexdigest()
                i,new=q.enqueue(a.project,a.role,key,a.priority,a.title,{"kind":"proposal","head":head,"paths":paths})
                print(f"Task {i}: {'queued' if new else 'already recorded'}")
            elif a.command=="changes":
                from .autonomy import markdown
                print(markdown(q),end="")
            elif a.command in ("autopilot-session","accept-base"):
                from .autopilot import accept_base,start_session
                project=cfg.projects.get(a.project)
                if not project:raise ValueError("Project not allowlisted")
                result=(start_session(q,cfg,Path(a.config).expanduser().absolute()) if a.command=="autopilot-session"
                        else accept_base(q,cfg,project,a.old,a.new,sys.stdin.buffer))
                print(json.dumps(result,sort_keys=True))
            elif a.command=="integration-bridge":
                from .merge_broker import bridge_request
                data=sys.stdin.buffer.read(20_001)
                if len(data)>20_000:raise ValueError("Bridge request exceeds limit")
                project=cfg.projects[a.project]
                print(json.dumps(bridge_request(q,cfg,project,json.loads(data)),sort_keys=True))
            elif a.command=="queue-integration-review":
                from .integration import enqueue_review
                result=enqueue_review(q,cfg,cfg.projects[a.project],a.author_task,pr=a.pr,head=a.head,base=a.base,candidate=a.candidate)
                print(json.dumps({"task":result[0],"created":result[1]}))
            elif a.command=="prepare-integration":
                from .integration import prepare_operation
                result=prepare_operation(q,cfg,cfg.projects[a.project],a.ticket,a.revision,a.review_task)
                print(json.dumps({"operation_id":result["operation_id"],"prepared":True,"sent":False}))
            elif a.command in ("finding-correction-plan","enroll-finding-correction"):
                from .defects import finding_plan,enroll_finding,load_evidence
                scope={"role":a.role,"title":a.title,"paths":a.file,"regression_paths":a.regression_file,"head":a.base,
                       "context":load_evidence(a.evidence,cfg),"severity":a.priority,"max_object_mb":a.max_object_mb}
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    with controller_lock(cfg.state):
                        if a.command=="finding-correction-plan":
                            result=finding_plan(q,cfg,a.project,a.source_task,a.finding,**scope)
                        else:
                            author,new=enroll_finding(q,cfg,a.approve_digest,a.project,a.source_task,a.finding,**scope)
                            # A repeat may name work that was since withdrawn or blocked.
                            state=q.db.execute("SELECT t.status AS author_status,c.status AS continuation_status FROM tasks t "
                                "JOIN correction_continuations c ON c.author_task=t.id WHERE t.id=?",(author,)).fetchone()
                            result={"author_task":author,"enrolled":new,**dict(state),"publication_authorized":False}
                finally:signal.signal(signal.SIGTERM,previous)
                print(json.dumps(result,indent=2))
            elif a.command in ("correction-continuation-plan","enroll-correction-continuation"):
                from .correction import continuation_plan,enroll_continuation
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    with controller_lock(cfg.state):
                        result=continuation_plan(q,cfg,a.project,a.author_task,a.regression_file,max_object_mb=a.max_object_mb)
                        if a.command=="enroll-correction-continuation":
                            result={"enrolled":enroll_continuation(q,cfg,result["plan"],a.approve_digest),
                                    "author_task":a.author_task,"publication_authorized":False}
                finally:signal.signal(signal.SIGTERM,previous)
                print(json.dumps(result,indent=2))
            elif a.command in ("publication-continuation-plan","enroll-publication-continuation","export-publication"):
                from .correction import publication_plan,enroll_publication,publication_export
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    with controller_lock(cfg.state):
                        if a.command=="export-publication":result=publication_export(q,cfg,a.author_task)
                        else:
                            result=publication_plan(q,cfg,a.author_task,regression_check=a.regression_check,
                                                    assertion_marker=a.assertion_marker)
                            if a.command=="enroll-publication-continuation":
                                result={"enrolled":enroll_publication(q,cfg,result["plan"],a.approve_digest),
                                        "author_task":a.author_task,"remote_writes":False}
                finally:signal.signal(signal.SIGTERM,previous)
                print(json.dumps(result,indent=2))
            elif a.command in ("integration-continuation-plan","enroll-integration-continuation"):
                from .correction import integration_plan,enroll_integration
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    with controller_lock(cfg.state):
                        enrolled=q.db.execute("SELECT 1 FROM correction_integrations WHERE author_task=?",(a.author_task,)).fetchone()
                        try:result=integration_plan(q,cfg,a.author_task,priority=a.priority)
                        except ValueError as error:
                            # Status matters most when the approval is no longer current.
                            if a.command!="integration-continuation-plan" or not enrolled:raise
                            result={"plan":None,"unavailable":str(error),"merge_authorized":False}
                        if a.command=="enroll-integration-continuation":
                            result={"enrolled":enroll_integration(q,cfg,result["plan"],a.approve_digest),"merge_authorized":False}
                        row=q.db.execute("SELECT status,result FROM correction_integrations WHERE author_task=?",(a.author_task,)).fetchone()
                        result.update(status=row["status"] if row else "not_enrolled",
                                      summary=json.loads(row["result"] or "{}").get("summary") if row else None)
                finally:signal.signal(signal.SIGTERM,previous)
                print(json.dumps(result,indent=2))
            elif a.command=="prepare-correction":
                from .correction import prepare_candidates
                project=cfg.projects.get(a.project)
                if not project:raise ValueError("Project not allowlisted")
                if a.approve_digest and not a.execute:raise ValueError("Approval requires explicit execution")
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    result=prepare_candidates(q,cfg,project,a.author_task,a.regression_file,
                        max_object_mb=a.max_object_mb,execute=a.execute,approved_digest=a.approve_digest)
                finally:signal.signal(signal.SIGTERM,previous)
                print(json.dumps(result,indent=2))
            elif a.command in ("correction-validation-plan","queue-correction-validation"):
                from .validation_queue import preview_correction_validation,enqueue_correction_validation
                args=(q,cfg,a.project,a.author_task,a.regression_file,a.preparation_digest)
                options={"variant":a.variant,"max_object_mb":a.max_object_mb}
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    if a.command=="correction-validation-plan":
                        print(json.dumps(preview_correction_validation(*args,**options),indent=2))
                    else:
                        task,new=enqueue_correction_validation(*args,a.approve_plan_digest,priority=a.priority,**options)
                        print(f"Local correction validation {task}: {'queued' if new else 'already recorded'}; no tests or model started")
                finally:signal.signal(signal.SIGTERM,previous)
            elif a.command=="patch":
                row=q.db.execute("SELECT project,result FROM tasks WHERE id=?",(a.task,)).fetchone()
                if not row or not row["result"]:
                    raise ValueError("No recorded proposal")
                report=json.loads(row["result"]);manifest=report.get("proposal")
                if not manifest or manifest["author_task"]!=a.task or row["project"] not in cfg.projects:
                    raise ValueError("Task has no allowlisted proposal")
                sys.stdout.write(load_verified(cfg.state,manifest,row["project"]).decode())
            elif a.command=="draft-plan":
                with controller_lock(cfg.state):
                    bundle=prepare_bundle(q,cfg,a.task,no_hosted_ci=a.no_hosted_ci)
                    path=save_bundle(cfg.state,bundle)
                plan=bundle["plan"]
                print(json.dumps({"private_bundle":str(path),"plan_sha256":bundle["plan_sha256"],
                                  "repository":plan["repository"],"base":plan["base_sha"],"branch":plan["branch"],
                                  "files":[f["path"] for f in plan["files"]],"expires_at":plan["expires_at"],
                                  "published":False},indent=2))
            elif a.command=="sync":
                with controller_lock(cfg.state):
                    try:
                        count,blocked=ingest(q,cfg)
                        print(json.dumps({"new_tasks":count,"blocked_sources":len(blocked)}))
                    except Pause as error:
                        q.pause(str(error))
                        print("GitHub intake quota blocked; inspect privately.");return 1
            elif a.command=="service-plan":
                print(f"Private LaunchAgent plan: {save_plan(cfg,Path(a.config))}")
                print("Not installed or started. Review and load it explicitly on this Mac.")
            elif a.command=="run":
                if not live_providers_authorized(cfg):
                    raise ValueError("Explicit live_analysis and existing-allowance opt-in required for each configured provider")
                previous=signal.signal(signal.SIGTERM,stop_signal)
                try:
                    n,why=drain(q,cfg,lambda t:run_analysis(t,cfg,note=lambda windows:usage.store(q,"claude",windows)),watch=a.watch,intake=a.sync,live=True,background=a.background,
                                local_runner=(lambda t:execute_queued(t,cfg)) if cfg.local_validation_queue_enabled else None,read_usage=codex_usage)
                finally:
                    signal.signal(signal.SIGTERM,previous)
                print(f"Dispatched {n} task(s); {why}")
            elif a.command=="pause":
                q.pause("Operator requested pause after active task",operator=True)
                print("Paused new dispatch; active analysis is not cancelled")
            elif a.command=="resume":
                with controller_lock(cfg.state):
                    q.recover()
                    q.resume(acknowledge_recovery=a.acknowledge_recovery)
                print("Dispatch enabled; run controller explicitly")
            elif a.command=="withdraw-proposal":
                with controller_lock(cfg.state):q.withdraw_proposal(a.task)
                print("Local proposal withdrawn; patch and review history retained, no remote action")
            elif a.command=="retry":
                with controller_lock(cfg.state):q.retry(a.task)
                print("Task requeued")
            elif a.command=="dashboard":serve(cfg.state,a.port,open_browser=a.open)
        finally:q.close()
        return 0
    except KeyboardInterrupt:return 130
    except (ValueError,OSError,RuntimeError,KeyError) as e:
        print(f"KikiOps: {e}",file=sys.stderr);return 1
