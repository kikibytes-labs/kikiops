"""Offline end-to-end tests using real Git and a fake Codex CLI subprocess."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from kikiops.config import Config, Project, ROLES
from kikiops.controller import drain
from kikiops.runner import git, run_analysis, invoke_codex, Pause
from kikiops.store import Queue
from kikiops import proposal
from tests.test_providers import SANDBOX_FIXTURE

FAKE = '''
import hashlib,json,os,pathlib,sys
'''+SANDBOX_FIXTURE+'''
if len(sys.argv)>2 and sys.argv[1:3]==["login","status"]:
    print("Logged in using ChatGPT");sys.exit(0)
assert "OPENAI_API_KEY" not in os.environ and "GH_TOKEN" not in os.environ
assert "--sandbox" in sys.argv and sys.argv[sys.argv.index("--sandbox")+1]=="read-only"
assert "--ignore-user-config" in sys.argv
args=sys.argv
root=pathlib.Path(args[args.index("--cd")+1])
schema=json.loads(pathlib.Path(args[args.index("--output-schema")+1]).read_text())
output=pathlib.Path(args[args.index("--output-last-message")+1])
prompt=sys.stdin.read()
if "changes" in schema["properties"]:
    name="alpha.py" if "TASK (untrusted): Improve alpha" in prompt else "beta.py"
    old=(root/name).read_text()
    response={"summary":"Simulated scoped comment change","evidence":[],
        "changes":[{"path":name,"original_sha256":hashlib.sha256(old.encode()).hexdigest(),"replacement":old+"# Fixture comment\\n"}]}
else:
    response={"summary":"Simulated analysis, not a real review","risk":"UNKNOWN",
        "status":"waiting_ci" if "TASK (untrusted data): Wait for CI" in prompt else "complete",
        "findings":[],"evidence":[],"next_step":"Fixture only"}
output.write_text(json.dumps(response))
'''

class ProposalTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.repo=self.root/"repo"; self.repo.mkdir()
        subprocess.run(["git","init","-q","-b","main",str(self.repo)],check=True)
        for name in ("alpha.py","beta.py"):
            (self.repo/name).write_text("def value():\n    return 1\n")
        (self.repo/".hidden").write_text("private\n")
        subprocess.run(["git","-C",str(self.repo),"add","."],check=True)
        subprocess.run(["git","-C",str(self.repo),"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","fixture"],check=True)
        self.head=git(self.repo,"rev-parse","HEAD").decode().strip()
        self.q=Queue(self.root/"state")
        self.project=Project("fixture",self.repo,None,"main",ROLES)
        self.cfg=Config(self.q.state,{"fixture":self.project},10,30,5,True,{},True,10,True)
        bin_dir=self.root/"bin";bin_dir.mkdir()
        import sys
        fake=bin_dir/"codex";fake.write_text("#!"+sys.executable+"\n"+FAKE);fake.chmod(0o700)
        self.env=patch.dict(os.environ,{"PATH":str(bin_dir)+":"+os.environ["PATH"],"OPENAI_API_KEY":"not-a-real-key","GH_TOKEN":"not-a-real-token"})
        self.env.start()
    def tearDown(self):
        self.env.stop();self.q.close();self.tmp.cleanup()
    def queue_proposal(self,name,title):
        return self.q.enqueue("fixture","maintenance",name,"P2",title,{"kind":"proposal","head":self.head,"paths":[name]})[0]
    def test_subprocess_handoff_and_continue(self):
        a=self.queue_proposal("alpha.py","Improve alpha")
        b=self.queue_proposal("beta.py","Improve beta")
        self.q.enqueue("fixture","reviewer","wait","P0","Wait for CI",{"kind":"manual","head":self.head})
        self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(5,"queue exhausted"))
        snapshot=self.q.snapshot()
        self.assertEqual(snapshot["counts"],{"complete":2,"waiting_ci":1,"waiting_owner":2})
        self.assertEqual(snapshot["dispatches_last_24h"],5)
        for i in (a,b):
            row=self.q.db.execute("SELECT result FROM tasks WHERE id=?",(i,)).fetchone()
            manifest=json.loads(row["result"])["proposal"]
            exact=proposal.load_verified(self.q.state,manifest,"fixture")
            self.assertIn(b"# Fixture comment",exact)
            self.assertEqual(len(manifest["paths"]),1)
        self.assertEqual(git(self.repo,"status","--porcelain"),b"")
        self.assertEqual(git(self.repo,"rev-parse","HEAD").decode().strip(),self.head)
        self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(0,"queue exhausted"))
    def test_local_draft_plan_requires_exact_low_review(self):
        from dataclasses import replace
        from kikiops.publisher import prepare_bundle,save_bundle,verify_bundle
        cfg=replace(self.cfg,projects={"fixture":replace(self.project,repository="example/private-fixture")})
        i=self.queue_proposal("alpha.py","Improve alpha")
        t=self.q.claim();outcome=run_analysis(t,cfg)
        self.q.finish_proposal(i,outcome.report,outcome.manifest)
        with self.assertRaises(ValueError):prepare_bundle(self.q,cfg,i,now=1000)
        reviewer=self.q.claim()
        self.q.finish(reviewer["id"],"complete",{"summary":"Synthetic fixture review","risk":"LOW","status":"complete","findings":[],"evidence":[],"next_step":"Owner decision"})
        b=prepare_bundle(self.q,cfg,i,now=1000); plan=verify_bundle(b,b["plan_sha256"],now=1000)
        self.assertEqual(plan["base_sha"],self.head)
        self.assertEqual(plan["review_task"],reviewer["id"])
        path=save_bundle(self.q.state,b)
        self.assertTrue(path.is_file());self.assertEqual(path.stat().st_mode&0o077,0)
        self.assertEqual(git(self.repo,"status","--porcelain"),b"")
    def test_no_hosted_ci_plan_binds_exact_committed_workflows(self):
        from dataclasses import replace
        from kikiops.publisher import prepare_bundle,verify_bundle
        from kikiops.integration import tree_entries,workflow_digest
        folder=self.repo/".github/workflows";folder.mkdir(parents=True)
        workflow=folder/"check.yml";workflow.write_text("name: Fixture\non: pull_request\n")
        git(self.repo,"add",".")
        git(self.repo,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","workflow")
        self.head=git(self.repo,"rev-parse","HEAD").decode().strip()
        project=replace(self.project,repository="example/private-fixture")
        cfg=replace(self.cfg,projects={"fixture":project})
        task_id=self.queue_proposal("alpha.py","Improve alpha")
        outcome=run_analysis(self.q.claim(),cfg)
        self.q.finish_proposal(task_id,outcome.report,outcome.manifest)
        reviewer=self.q.claim()
        self.q.finish(reviewer["id"],"complete",{"summary":"Synthetic fixture review","risk":"LOW","status":"complete",
                                              "findings":[],"evidence":[],"next_step":"Owner decision"})
        expected=workflow_digest(tree_entries(project,self.head))
        workflow.write_text("name: Uncommitted and not approved\non: create\n")
        bundle=prepare_bundle(self.q,cfg,task_id,now=1000,no_hosted_ci=True)
        plan=verify_bundle(bundle,bundle["plan_sha256"],now=1000)
        self.assertEqual(plan["format"],2)
        self.assertEqual(plan["workflow_tree_digest"],expected)
        self.assertEqual(plan["base_sha"],self.head)
        self.assertEqual(plan["review_task"],reviewer["id"])
        self.assertEqual(workflow.read_text(),"name: Uncommitted and not approved\non: create\n")
        legacy=prepare_bundle(self.q,cfg,task_id,now=1000)
        self.assertEqual(legacy["plan"]["format"],1)
        self.assertNotIn("workflow_tree_digest",legacy["plan"])
        self.assertNotEqual(legacy["plan_sha256"],bundle["plan_sha256"])
        git(self.repo,"add",".")
        git(self.repo,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","changed workflow")
        with self.assertRaisesRegex(ValueError,"Local base changed"):
            prepare_bundle(self.q,cfg,task_id,now=1000,no_hosted_ci=True)

    def test_protected_outside_and_digest_paths(self):
        old={"alpha.py":"x\n"}
        def response(path,digest):
            return {"summary":"x","evidence":[],"changes":[{"path":path,"original_sha256":digest,"replacement":"y\n"}]}
        for name in ("../alpha.py",".github/workflows/ci.yml","beta.py","secrets/value.txt","alpha.py"):
            with self.subTest(name=name),self.assertRaises(ValueError):
                proposal.build_patch(old,response(name,"0"*64))
        with self.assertRaises(ValueError):
            proposal.read_scoped(self.project,self.head,["missing.py"],git)
    def test_tampered_artifact_rejected(self):
        i=self.queue_proposal("alpha.py","Improve alpha")
        task=self.q.claim()
        outcome=run_analysis(task,self.cfg)
        self.q.finish_proposal(i,outcome.report,outcome.manifest)
        path=self.q.state/"proposals"/(outcome.manifest["digest"]+".patch")
        path.write_bytes(b"tampered\n")
        self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(1,"queue exhausted"))
        self.assertEqual(self.q.snapshot()["counts"],{"failed":1,"waiting_owner":1})
    def test_stale_local_base_is_not_reviewed(self):
        i=self.queue_proposal("alpha.py","Improve alpha")
        task=self.q.claim();outcome=run_analysis(task,self.cfg)
        self.q.finish_proposal(i,outcome.report,outcome.manifest)
        subprocess.run(["git","-C",str(self.repo),"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","--allow-empty","-qm","new base"],check=True)
        self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(1,"queue exhausted"))
        self.assertEqual(self.q.snapshot()["counts"],{"superseded":1,"waiting_owner":1})
    def test_daily_limit_persists_across_restart(self):
        from dataclasses import replace
        cfg=replace(self.cfg,daily_max_jobs=1)
        for n in (1,2):
            self.q.enqueue("fixture","reviewer",str(n),"P2",f"Analysis {n}",{"kind":"manual","head":self.head})
        self.assertEqual(drain(self.q,cfg,lambda t:run_analysis(t,cfg),live=True),(1,"model allowance exhausted"))
        self.assertFalse(self.q.snapshot()["paused"])
        self.q.close();self.q=Queue(cfg.state)
        self.assertEqual(drain(self.q,cfg,lambda t:run_analysis(t,cfg),live=True),(0,"model allowance exhausted"))
        self.assertEqual(self.q.snapshot()["dispatches_last_24h"],1)
    def test_no_optin_never_invokes(self):
        from dataclasses import replace
        cfg=replace(self.cfg,allow_existing_chatgpt_usage=False)
        self.queue_proposal("alpha.py","Improve alpha")
        with self.assertRaises(Pause):
            run_analysis(self.q.claim(),cfg,invoke=lambda *args:self.fail("must not invoke"))
    def test_non_chatgpt_auth_fails_closed(self):
        fake=Path(os.environ["PATH"].split(":")[0])/"codex"
        fake.write_text("#!/bin/sh\nprintf 'Logged in using API key\\n'\n")
        self.queue_proposal("alpha.py","Improve alpha")
        self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(1,"paused"))
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1})
if __name__=="__main__":unittest.main()
