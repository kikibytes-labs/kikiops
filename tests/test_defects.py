"""Synthetic owner-evidence, policy, proposal and conflict regression tests."""
from contextlib import redirect_stdout,redirect_stderr
from dataclasses import replace
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from kikiops.cli import main
from kikiops.config import Config,Project,ROLES,load
from kikiops.defects import approval,evidence,load_evidence
from kikiops.proposal import digest,load_verified
from kikiops.publisher import prepare_bundle
from kikiops.runner import run_analysis
from kikiops.store import Queue

CONTEXT={"evidence_type":"reproduced","expected":"Fixture returns 2","observed":"Fixture returns 1",
         "contract_basis":"Synthetic documented fixture return contract","reproduction":"Call fixture value function",
         "regression_validation":"Assert value is 2 and unrelated cases are unchanged"}

class DefectTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        self.git("init","-b","main");self.git("config","user.name","Fixture");self.git("config","user.email","fixture@example.invalid")
        (self.repo/"value.py").write_text("def value():\n    return 1\n")
        (self.repo/"other.py").write_text("x=1\n")
        self.git("add",".");self.git("commit","-m","fixture");self.head=self.git("rev-parse","HEAD")
        self.q=Queue(self.root/"state")
        self.project=Project("fixture",self.repo,"example/private-fixture","main",ROLES)
        self.cfg=Config(self.q.state,{"fixture":self.project},10,30,5,True,{},True,10,True)
        self.enabled=replace(self.cfg,projects={"fixture":replace(self.project,defect_policy="evidence_backed_proposals")})
        self.approved=approval("fixture","correctness",self.head,["value.py"],CONTEXT)
        self.payload={"kind":"defect_proposal","head":self.head,"paths":["value.py"],"defect":self.approved}
    def tearDown(self):
        self.q.close();self.tmp.cleanup()
    def git(self,*args):
        return subprocess.check_output(["git","-C",str(self.repo),*args],stderr=subprocess.DEVNULL).decode().strip()
    def author(self,key="defect",payload=None):
        return self.q.enqueue("fixture","correctness",key,"P1","Fixture defect",self.payload if payload is None else payload)[0]
    def fake_patch(self,cfg,root,tree,schema,prompt):
        self.assertIn("explicitly authorized to propose a bounded correction",prompt)
        self.assertIn("Fixture returns 2",prompt)
        old=(tree/"value.py").read_text()
        return {"summary":"Synthetic proposed correction","changes":[{"path":"value.py","original_sha256":digest(old.encode()),"replacement":old.replace("return 1","return 2")}],"evidence":[]}
    def complete_review(self,prompt):
        self.assertIn("owner-authorized DEFECT PROPOSAL",prompt)
        self.assertIn("Fixture returns 1",prompt)
        return {"summary":"Synthetic review","risk":"LOW","status":"complete","findings":[],"evidence":[],"next_step":"manual"}
    def test_default_denies_and_explicit_lane_never_publishes(self):
        task_id=self.author()
        task=self.q.claim()
        with self.assertRaisesRegex(ValueError,"Explicit project defect"):
            run_analysis(task,self.cfg,invoke=lambda *a:self.fail("disabled policy invoked"))
        result=run_analysis(task,self.enabled,invoke=self.fake_patch)
        self.assertEqual(result.manifest["defect"],self.approved)
        self.q.finish_proposal(task_id,result.report,result.manifest)
        reviewer=self.q.claim()
        report=run_analysis(reviewer,self.enabled,invoke=lambda *args:self.complete_review(args[-1]))
        self.q.finish(reviewer["id"],"complete",report)
        with self.assertRaisesRegex(ValueError,"cannot enter"):
            prepare_bundle(self.q,self.enabled,task_id)
        with self.assertRaisesRegex(ValueError,"cannot enter"):
            prepare_bundle(self.q,self.enabled,task_id,no_hosted_ci=True)
        self.assertIn(b"return 2",load_verified(self.q.state,result.manifest,"fixture"))
        self.assertEqual(self.git("status","--porcelain"),"")
        self.assertEqual(self.git("rev-parse","HEAD"),self.head)
    def test_tampered_context_or_role_no_invocation(self):
        tampered=dict(self.approved,evidence=dict(CONTEXT,observed="Different"))
        task_id=self.author(payload=dict(self.payload,defect=tampered))
        with self.assertRaises(ValueError):run_analysis(self.q.claim(),self.enabled,invoke=lambda *a:self.fail("tampered evidence invoked"))
    def test_revoke_policy_before_review(self):
        task_id=self.author();out=run_analysis(self.q.claim(),self.enabled,invoke=self.fake_patch)
        self.q.finish_proposal(task_id,out.report,out.manifest)
        report=run_analysis(self.q.claim(),self.cfg,invoke=lambda *a:self.fail("revoked policy invoked"))
        self.assertEqual(report["status"],"superseded")
    def test_overlap_and_withdraw_pending_review(self):
        first=self.author()
        def propose(key,path):
            return self.q.enqueue("fixture","maintenance",key,"P2","Fixture maintenance",{"kind":"proposal","head":self.head,"paths":[path]})
        with self.assertRaisesRegex(ValueError,"Overlapping unresolved"):propose("overlap","value.py")
        other,_=propose("other","other.py")
        out=run_analysis(self.q.claim(),self.enabled,invoke=self.fake_patch)
        self.q.finish_proposal(first,out.report,out.manifest)
        with self.assertRaises(ValueError):self.q.retry(first)
        with self.assertRaises(ValueError):propose("overlap","value.py")
        self.q.withdraw_proposal(first)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":1,"superseded":2})
        self.assertTrue(propose("overlap","value.py")[1])
        self.assertIn(b"return 2",load_verified(self.q.state,out.manifest,"fixture"))
        with self.assertRaises(ValueError):self.q.retry(first)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":2,"superseded":2})
    def test_retry_cannot_bypass_overlap(self):
        task_id=self.author()
        task=self.q.claim();self.q.finish(task["id"],"failed",{"summary":"Synthetic failure"})
        other,_=self.q.enqueue("fixture","maintenance","replacement","P2","Fixture",{"kind":"proposal","head":self.head,"paths":["value.py"]})
        with self.assertRaisesRegex(ValueError,"Overlapping unresolved"):self.q.retry(task_id)
        self.q.withdraw_proposal(other)
        self.q.retry(task_id)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":1,"superseded":1})
    def test_refuse_withdraw_running(self):
        task_id=self.author();out=run_analysis(self.q.claim(),self.enabled,invoke=self.fake_patch)
        self.q.finish_proposal(task_id,out.report,out.manifest)
        reviewer=self.q.claim()
        with self.assertRaisesRegex(ValueError,"reviewer is running"):self.q.withdraw_proposal(task_id)
        self.q.finish(reviewer["id"],"complete",self.complete_review("owner-authorized DEFECT PROPOSAL Fixture returns 1"))
        self.q.withdraw_proposal(task_id)
        self.assertEqual(self.q.snapshot()["counts"],{"complete":1,"superseded":1})
    def test_evidence_file_and_config_cli(self):
        evidence_path=self.root/"evidence.json";evidence_path.write_text(json.dumps(CONTEXT));evidence_path.chmod(0o600)
        self.assertEqual(load_evidence(evidence_path,self.cfg),CONTEXT)
        for bad in (dict(CONTEXT,observed=CONTEXT["expected"]),dict(CONTEXT,evidence_type="speculation"),
                    dict(CONTEXT,publication=True)):
            with self.assertRaises(ValueError):evidence(bad)
        config=self.root/"config.json"
        raw={"state":str(self.q.state),"live_analysis":True,"allow_existing_chatgpt_usage":True,"live_proposals":True,
             "projects":[{"name":"fixture","path":str(self.repo),"roles":list(ROLES)}]}
        config.write_text(json.dumps(raw));config.chmod(0o600)
        self.assertEqual(load(config).projects["fixture"].defect_policy,"behavior_preserving")
        args=["--config",str(config),"propose-defect","fixture","correctness","Fixture","--file","value.py","--base",self.head,
              "--evidence",str(evidence_path),"--acknowledge-defect-proposal"]
        with redirect_stderr(io.StringIO()):self.assertEqual(main(args),1)
        raw["projects"][0]["defect_policy"]="evidence_backed_proposals";config.write_text(json.dumps(raw))
        with redirect_stdout(io.StringIO()):self.assertEqual(main(args),0)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":1})
        self.assertEqual(self.q.usage_count(),0)
        evidence_path.chmod(0o644)
        with self.assertRaises(ValueError):load_evidence(evidence_path,self.enabled)
if __name__=="__main__":unittest.main()
