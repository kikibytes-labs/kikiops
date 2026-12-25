"""Offline queue-to-validation-to-review handoff using real local Git and fake container/model."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from kikiops.config import Config, Project, ROLES, load
from kikiops.controller import drain
from kikiops.github import normalize, key_for
from kikiops.local_validation import run_local, digest, validate_plan
from kikiops.runner import run_analysis, demo_runner
from kikiops.store import Queue
from kikiops.validation_queue import enqueue_validation, execute_queued, reviewer_evidence


class FakeExecutor:
    def __init__(self, fixture):
        self.fixture=fixture

    def fingerprint(self):
        return {"engine":"local-fixture","image":"fixture"}

    def run(self, source, check, *, name):
        self.fixture.executions.append(check["name"])
        assert (source/"src.py").read_text()=="value = 2\n"
        status=self.fixture.statuses.get(check["name"],"passed")
        return {"status":status,"exit_code":0 if status=="passed" else 1,
                "output_tail":"SYNTHETIC_PRIVATE_OUTPUT_TAIL","detail":"fixture only",
                "cleanup_confirmed":True}


class ValidationQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        self.git("init","-qb","main")
        (self.repo/"src.py").write_text("value = 1\n")
        self.git("add",".");self.commit("base")
        self.base=self.git("rev-parse","HEAD").decode().strip()
        (self.repo/"src.py").write_text("value = 2\n")
        self.git("add",".");self.commit("candidate")
        self.head=self.git("rev-parse","HEAD").decode().strip()
        self.state=self.root/"state";self.q=Queue(self.state)
        self.plan_path=self.root/"validation.local.json"
        self.plan={"schema":1,"enabled":True,"isolated_host_acknowledged":True,"project":"sample",
                   "docker_socket":"/var/run/docker.sock","image_id":"sha256:"+"2"*64,
                   "environment_epoch":"fixture","cache_hours":24,"max_snapshot_mb":16,
                   "resources":{"cpus":1,"memory_mb":1024,"workspace_mb":512,"pids":128},
                   "full_paths":[],"checks":[
                       {"name":"core","argv":["/bin/true"],"timeout_seconds":5,"paths":[]},
                       {"name":"source","argv":["/bin/true"],"timeout_seconds":5,"paths":["src.py"]},
                       {"name":"docs","argv":["/bin/true"],"timeout_seconds":5,"paths":["docs/"]}]}
        self.write_plan()
        self.project=Project("sample",self.repo,"example/example","main",ROLES,validation_plan=self.plan_path)
        self.cfg=Config(self.state,{"sample":self.project},10,30,5,True,allow_existing_chatgpt_usage=True,
                        daily_max_jobs=10,local_validation_queue_enabled=True,daily_max_local_jobs=2)
        self.executions=[];self.statuses={};self.models=[]

    def tearDown(self):self.q.close();self.tmp.cleanup()

    def git(self,*args):
        return subprocess.run(["git","-C",str(self.repo),*args],capture_output=True,check=True).stdout

    def commit(self,msg):
        self.git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm",msg)

    def write_plan(self):
        self.plan_path.write_text(json.dumps(self.plan));self.plan_path.chmod(0o600)

    def local(self,*a,**k):
        return run_local(*a,**k,executor_factory=lambda *a:FakeExecutor(self))

    def execute(self,task):
        return execute_queued(task,self.cfg,local=self.local)

    def enqueue(self,*,review_task=None,targeted=False,cfg=None,digest_override=None):
        return enqueue_validation(self.q,cfg or self.cfg,"sample",self.head,self.base,
                                  digest_override or digest(validate_plan(self.plan,self.project)),
                                  review_task=review_task,targeted=targeted)

    def pr(self, *, risk="LOW",waiting=True):
        evidence=normalize({"number":2,"title":"Fixture PR","baseRefName":"main","headRefOid":self.head,
                            "baseRefOid":self.base,"statusCheckRollup":[]})
        i,_=self.q.enqueue("sample","reviewer",key_for(evidence),"P2","PR review",{"kind":"pr","repository":"example/example","evidence":evidence})
        if waiting:
            task=self.q.claim(daily_limit=10)
            report={**demo_runner(task),"risk":risk,"status":"waiting_ci"}
            self.q.finish(i,"waiting_ci",report)
        return i

    def model(self,task):
        self.models.append(task["id"])
        return demo_runner(task)

    def row(self,i):
        return self.q.db.execute("SELECT * FROM tasks WHERE id=?",(i,)).fetchone()

    def test_complete_local_to_waiting_review_end_to_end(self):
        pr=self.pr()
        val,new=self.enqueue(review_task=pr)
        self.assertTrue(new)
        self.assertFalse(self.enqueue(review_task=pr)[1])
        self.assertEqual(self.executions,[])
        def invoke(config,root,tree,schema,prompt):
            self.assertIn('"status": "full_passed"',prompt)
            self.assertNotIn("SYNTHETIC_PRIVATE_OUTPUT_TAIL",prompt)
            self.assertNotIn(str(self.plan_path),prompt)
            self.assertIn("does not verify required GitHub checks",prompt)
            self.models.append(pr)
            return {"summary":"Fixture review", "risk":"LOW","status":"complete","findings":[],"evidence":[],"next_step":"Owner review"}
        def actual_review(t):
            return run_analysis(t,self.cfg,invoke=invoke)
        def lookup(*a,**k):
            return reviewer_evidence(*a,**k,local=self.local)
        with patch("kikiops.runner.fresh",return_value=True),patch("kikiops.runner.reviewer_evidence",side_effect=lookup):
            self.assertEqual(drain(self.q,self.cfg,actual_review,live=True,local_runner=self.execute),(2,"queue exhausted"))
        self.assertEqual(self.executions,["core","source","docs"])
        self.assertEqual(self.models,[pr])
        self.assertEqual(self.row(pr)["status"],"complete")
        self.assertEqual(self.row(val)["status"],"complete")
        self.assertEqual(self.q.usage_count(),2)  # one earlier fixture review plus one actual handoff
        self.assertEqual(self.q.local_usage_count(),1)
        archived=self.q.db.execute("SELECT prior_result FROM local_review_handoffs WHERE review_task_id=?",(pr,)).fetchone()
        self.assertEqual(json.loads(archived["prior_result"])["status"],"waiting_ci")
        self.assertNotIn("SYNTHETIC_PRIVATE_OUTPUT_TAIL",self.row(val)["result"])

    def test_local_budget_does_not_hold_independent_model_work(self):
        one,_=self.enqueue();two,_=self.enqueue(targeted=True)
        ordinary,_=self.q.enqueue("sample","correctness","other","P2","Unrelated",{"kind":"demo"})
        cfg=replace(self.cfg,daily_max_local_jobs=1)
        count,why=drain(self.q,cfg,self.model,live=True,local_runner=self.execute)
        self.assertEqual(count,2)
        self.assertEqual(why,"local validation pending approval or capacity")
        self.assertEqual(self.row(one)["status"],"complete")
        self.assertEqual(self.row(two)["status"],"ready")
        self.assertEqual(self.row(ordinary)["status"],"complete")
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.local_usage_count(),1)
        self.assertFalse(self.q.snapshot()["paused"])
        self.q.close();self.q=Queue(self.state)
        self.assertEqual(drain(self.q,cfg,self.model,live=True,local_runner=self.execute)[0],0)

    def test_model_cap_keeps_local_work_eligible_across_restart(self):
        prior=self.pr()
        pending,_=self.q.enqueue("sample","correctness","pending-model","P0","Pending",{"kind":"demo"})
        val,_=self.enqueue()
        cfg=replace(self.cfg,daily_max_jobs=1)
        self.q.close();self.q=Queue(self.state)
        self.assertEqual(drain(self.q,cfg,self.model,live=True,local_runner=self.execute),
                         (1,"model allowance exhausted"))
        self.assertEqual(self.row(val)["status"],"complete")
        self.assertEqual(self.row(pending)["status"],"ready")
        self.assertEqual(self.models,[])
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.local_usage_count(),1)
        self.assertFalse(self.q.snapshot()["paused"])
        self.q.close();self.q=Queue(self.state)
        self.assertEqual(drain(self.q,cfg,self.model,live=True,local_runner=self.execute),
                         (0,"model allowance exhausted"))
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM usage").fetchone()[0],1)

    def test_background_budget_wait_accepts_later_local_work(self):
        self.pr()
        pending,_=self.q.enqueue("sample","correctness","pending-model","P0","Pending",{"kind":"demo"})
        cfg=replace(self.cfg,daily_max_jobs=1,background_enabled=True)
        sleeps=[];local=[]
        def arrive(seconds):
            sleeps.append(seconds)
            self.assertEqual(self.q.snapshot()["controller_state"],"budget_wait")
            if len(sleeps)==1:local.append(self.enqueue()[0])
            else:self.q.pause("Operator stopped acceptance")
        self.assertEqual(drain(self.q,cfg,self.model,live=True,watch=True,background=True,
                               local_runner=self.execute,sleep=arrive),(1,"paused"))
        self.assertEqual(sleeps,[5,5])
        self.assertEqual(self.row(local[0])["status"],"complete")
        self.assertEqual(self.row(pending)["status"],"ready")
        self.assertEqual(self.models,[])
        self.assertEqual(self.q.usage_count(),1)

    def test_budget_expiry_uses_original_reservations_without_refund(self):
        with patch("kikiops.store.time.time",return_value=1_000_000):self.pr()
        self.q.enqueue("sample","correctness","pending-model","P0","Pending",{"kind":"demo"})
        cfg=replace(self.cfg,daily_max_jobs=1)
        with patch("kikiops.store.time.time",return_value=1_086_399):
            self.assertEqual(drain(self.q,cfg,self.model,live=True),(0,"model allowance exhausted"))
        with patch("kikiops.store.time.time",return_value=1_086_401):
            self.assertEqual(drain(self.q,cfg,self.model,live=True),(1,"model allowance exhausted"))
            self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(len(self.models),1)
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM usage").fetchone()[0],2)

    def test_explicit_and_recovery_pauses_still_block_both_lanes(self):
        self.pr();val,_=self.enqueue()
        for recovery in (False,True):
            with self.subTest(recovery=recovery):
                self.q.pause("Operator pause",recovery=recovery)
                self.assertEqual(drain(self.q,replace(self.cfg,daily_max_jobs=1),self.model,
                                       live=True,local_runner=self.execute),(0,"paused"))
                self.assertEqual(self.row(val)["status"],"ready")
                self.assertEqual(self.executions,[])
                self.assertEqual(self.q.local_usage_count(),0)

    def test_legacy_budget_pause_is_never_automatically_cleared(self):
        with patch("kikiops.store.time.time",return_value=1_000_000):self.pr()
        val,_=self.enqueue()
        self.q.pause("Rolling 24-hour dispatch cap reached")
        self.q.close();self.q=Queue(self.state)
        with patch("kikiops.store.time.time",return_value=1_086_401):
            self.assertEqual(drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True),(0,"paused"))
            self.assertEqual(self.row(val)["status"],"ready")
            self.assertEqual(self.q.usage_count(),0)
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM usage").fetchone()[0],1)
        self.q.resume()
        self.assertFalse(self.q.snapshot()["paused"])
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM usage").fetchone()[0],1)

    def test_running_watcher_dispatches_only_newly_available_model_capacity(self):
        clock=[1_000_000]
        cfg=replace(self.cfg,daily_max_jobs=1,background_enabled=True)
        with patch("kikiops.store.time.time",side_effect=lambda:clock[0]):
            self.pr()
            for i in range(2):self.q.enqueue("sample","correctness",str(i),"P0","Pending",{"kind":"demo"})
            sleeps=[]
            def advance(seconds):
                sleeps.append(seconds)
                self.assertEqual(self.q.snapshot()["controller_state"],"budget_wait")
                if len(sleeps)==1:clock[0]+=86401
                else:self.q.pause("Operator stopped acceptance")
            self.assertEqual(drain(self.q,cfg,self.model,live=True,watch=True,background=True,sleep=advance),(1,"paused"))
            self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(sleeps,[5,5])
        self.assertEqual(len(self.models),1)
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM usage").fetchone()[0],2)

    def test_provider_quota_failure_still_holds_pending_local_work(self):
        from kikiops.runner import Pause
        self.q.enqueue("sample","correctness","provider-quota","P0","Quota",{"kind":"demo"})
        val,_=self.enqueue()
        def quota(task):raise Pause("Provider quota reached")
        self.assertEqual(drain(self.q,self.cfg,quota,live=True,local_runner=self.execute),(1,"paused"))
        self.assertEqual(self.row(val)["status"],"ready")
        self.assertEqual(self.executions,[])
        self.assertEqual(self.q.local_usage_count(),0)
        self.assertEqual(self.q.usage_count(),1)

    def test_both_allowances_exhausted_wait_without_dispatch_or_spin(self):
        self.pr();self.enqueue()
        cfg=replace(self.cfg,daily_max_jobs=1,daily_max_local_jobs=1,background_enabled=True)
        self.assertEqual(drain(self.q,cfg,None,local_runner=self.execute,local_only=True),(1,"local queue exhausted"))
        second,_=self.enqueue(targeted=True)
        self.q.enqueue("sample","correctness","pending","P0","Pending",{"kind":"demo"})
        sleeps=[]
        def stop(seconds):
            sleeps.append(seconds)
            self.assertEqual(self.q.snapshot()["controller_state"],"budget_wait")
            self.q.pause("Operator stopped acceptance")
        self.assertEqual(drain(self.q,cfg,self.model,live=True,watch=True,background=True,
                               local_runner=self.execute,sleep=stop),(0,"paused"))
        self.assertEqual(sleeps,[5])
        self.assertEqual(self.row(second)["status"],"ready")
        self.assertEqual(self.models,[])
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.local_usage_count(),1)

    def test_local_only_has_no_model_or_remote_intake(self):
        val,_=self.enqueue()
        pr=self.pr(waiting=False)
        count,why=drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)
        self.assertEqual((count,why),(1,"local queue exhausted"))
        self.assertEqual(self.row(val)["status"],"complete")
        self.assertEqual(self.row(pr)["status"],"ready")
        self.assertEqual(self.q.usage_count(),0)
        self.assertEqual(self.q.local_usage_count(),1)

    def test_disabled_queue_preserves_pending_task(self):
        val,_=self.enqueue()
        cfg=replace(self.cfg,local_validation_queue_enabled=False)
        model,_=self.q.enqueue("sample","correctness","other","P2","Unrelated",{"kind":"demo"})
        self.assertEqual(drain(self.q,cfg,self.model,live=True,local_runner=self.execute)[0],1)
        self.assertEqual(self.row(val)["status"],"ready")
        self.assertEqual(self.row(model)["status"],"complete")
        self.assertEqual(self.executions,[])

    def test_approval_digest_and_changed_plan_fail_closed(self):
        with self.assertRaises(ValueError):self.enqueue(digest_override="0"*64)
        val,_=self.enqueue()
        self.plan["environment_epoch"]="changed"
        self.write_plan()
        other,_=self.q.enqueue("sample","correctness","other","P2","Unrelated",{"kind":"demo"})
        self.assertEqual(drain(self.q,self.cfg,self.model,live=True,local_runner=self.execute)[0],2)
        self.assertEqual(self.row(val)["status"],"failed")
        self.assertEqual(self.row(other)["status"],"complete")
        self.assertEqual(self.executions,[])

    def test_changed_repo_binding_never_executes_approved_candidate(self):
        val,_=self.enqueue()
        new=replace(self.project,repository="example/different")
        cfg=replace(self.cfg,projects={"sample":new})
        result=drain(self.q,cfg,None,local_runner=lambda t:execute_queued(t,cfg,local=self.local),local_only=True)
        self.assertEqual(result[0],1)
        self.assertEqual(self.row(val)["status"],"failed")
        self.assertEqual(self.executions,[])

    def test_failed_local_checks_require_explicit_retry_and_do_not_wake_review(self):
        pr=self.pr()
        val,_=self.enqueue(review_task=pr)
        self.statuses={"source":"failed"}
        self.assertEqual(drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)[0],1)
        self.assertEqual(self.row(pr)["status"],"waiting_ci")
        self.assertEqual(self.row(val)["status"],"waiting_owner")
        self.assertEqual(drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)[0],0)
        self.statuses={}
        self.q.retry(val)
        self.assertTrue(json.loads(self.row(val)["payload"])["retry_failed"])
        self.assertEqual(drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)[0],1)
        self.assertEqual(self.executions,["core","source","docs","source"])
        self.assertEqual(self.row(pr)["status"],"ready")
        self.assertEqual(self.row(val)["status"],"complete")
        self.assertEqual(self.q.local_usage_count(),2)

    def test_targeted_and_high_risk_review_never_woken(self):
        pr=self.pr(risk="HIGH")
        val,_=self.enqueue(review_task=pr)
        drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)
        self.assertEqual(self.row(pr)["status"],"waiting_ci")
        self.assertEqual(self.row(val)["status"],"complete")
        notify=self.q.db.execute("SELECT count(*) FROM local_review_handoffs").fetchone()[0]
        self.assertEqual(notify,0)
        # Another exact PR with targeted-only evidence.
        ev=normalize({"number":3,"title":"Another","baseRefName":"main","headRefOid":self.head,
                      "baseRefOid":self.base,"statusCheckRollup":[]})
        pr2,_=self.q.enqueue("sample","reviewer",key_for(ev),"P2","Other",{"kind":"pr","repository":"example/example","evidence":ev})
        t=self.q.claim();self.q.finish(t["id"],"waiting_ci",{"summary":"Wait","risk":"LOW"})
        val2,_=self.enqueue(review_task=pr2,targeted=True)
        drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)
        self.assertEqual(self.row(pr2)["status"],"waiting_ci")
        self.assertEqual(json.loads(self.row(val2)["result"])["local_validation"]["status"],"targeted_passed")

    def test_linked_review_superseded_no_wake(self):
        pr=self.pr()
        val,_=self.enqueue(review_task=pr)
        self.q.supersede("sample",2,"new-head")
        drain(self.q,self.cfg,None,local_runner=self.execute,local_only=True)
        self.assertEqual(self.row(val)["status"],"complete")
        self.assertEqual(self.row(pr)["status"],"superseded")

    def test_config_file_private_and_plan_named(self):
        path=self.root/"config.json"
        raw={"state":str(self.state),"local_validation_queue_enabled":True,"projects":[
            {"name":"sample","path":str(self.repo),"repository":"example/example","validation_plan":"validation.local.json"}]}
        path.write_text(json.dumps(raw));path.chmod(0o600)
        cfg=load(path)
        # Named sibling plans are anchored to the resolved config directory.
        self.assertEqual(cfg.projects["sample"].validation_plan,self.plan_path.resolve())
        self.assertTrue(cfg.local_validation_queue_enabled)
        self.assertEqual(cfg.daily_max_local_jobs,2)
        path.chmod(0o644)
        with self.assertRaises(ValueError):load(path)
        path.chmod(0o600)
        raw["projects"][0]["validation_plan"]="../validation.json";path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(path)

    def test_reviewer_cache_unavailable_is_not_success(self):
        r=reviewer_evidence(self.cfg,self.project,self.head,self.base,local=lambda *a,**k:(_ for _ in ()).throw(ValueError("private")))
        self.assertEqual(r["status"],"unavailable")
        self.assertFalse(r["merge_authorized"])


if __name__=="__main__":unittest.main()
