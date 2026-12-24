"""Exact candidate, independent local queue and snapshot regression fixtures."""
from dataclasses import replace
from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from kikiops.config import Config, Project, ROLES, load
from kikiops.dependencies import review_plan, enqueue_review
from kikiops.runner import run_analysis,snapshot,git as read_git
from kikiops.store import Queue
from kikiops.proposal import check_path,persist,load_verified

class CandidateTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        self.git("init","-b","main");self.git("config","user.name","Fixture");self.git("config","user.email","fixture@example.invalid")
        (self.repo/"package.json").write_text('{"dependencies":{"fixture":"1.0.0"}}\n')
        (self.repo/"package-lock.json").write_text('{"fixture":"1.0.0"}\n')
        (self.repo/"actual.py").write_text("value=1\n")
        (self.repo/".gitattributes").write_text("actual.py export-ignore\nsub.txt export-subst\n")
        (self.repo/"sub.txt").write_text("$Format:%H$\n")
        self.git("add",".");self.git("commit","-m","base");self.base=self.git("rev-parse","HEAD")
        self.git("switch","-c","candidate")
        (self.repo/"package.json").write_text('{"dependencies":{"fixture":"1.0.1"}}\n')
        (self.repo/"package-lock.json").write_text('{"fixture":"1.0.1"}\n')
        (self.repo/"actual.py").write_text("value=2\n")
        self.git("add",".");self.git("commit","-m","candidate");self.head=self.git("rev-parse","HEAD")
        self.q=Queue(self.root/"state")
        self.project=Project("fixture",self.repo,None,"main",ROLES)
        self.cfg=Config(self.q.state,{"fixture":self.project},10,30,5,True,{},True,10,True)
    def tearDown(self):
        self.q.close();self.tmp.cleanup()
    def git(self,*args):
        return subprocess.check_output(["git","-C",str(self.repo),*args],stderr=subprocess.DEVNULL).decode().strip()
    def test_plan_and_review_exact_candidate(self):
        packet,diff=review_plan(self.project,self.head,self.base)
        self.assertEqual(packet["plan"]["changed_other_files"],1)
        self.assertIn(b"value=2",diff)
        self.assertFalse(packet["plan"]["merge_authorized"])
        with self.assertRaises(ValueError):enqueue_review(self.q,self.project,self.head,self.base,"0"*64)
        id,new=enqueue_review(self.q,self.project,self.head,self.base,packet["plan_sha256"])
        self.assertTrue(new)
        self.assertEqual(enqueue_review(self.q,self.project,self.head,self.base,packet["plan_sha256"]),(id,False))
        t=self.q.claim()
        def fixture(cfg,root,tree,schema,prompt):
            self.assertIn("1.0.1",prompt)
            self.assertIn("value=2",prompt)
            self.assertIn("Owner-prepared local dependency candidate",prompt)
            self.assertEqual((tree/"actual.py").read_text(),"value=2\n")
            self.assertEqual((tree/"sub.txt").read_text(),"$Format:%H$\n")
            return {"summary":"Fixture","risk":"UNKNOWN","status":"waiting_owner","findings":[],"evidence":[],"next_step":"manual"}
        report=run_analysis(t,self.cfg,invoke=fixture)
        self.assertEqual(report["status"],"waiting_owner")
        self.assertEqual(self.git("status","--porcelain"),"")
        self.assertEqual(self.git("rev-parse","HEAD"),self.head)
    def test_stale_and_wrong_scope(self):
        packet,_=review_plan(self.project,self.head,self.base)
        enqueue_review(self.q,self.project,self.head,self.base,packet["plan_sha256"])
        self.git("branch","-f","main",self.head)
        self.assertEqual(run_analysis(self.q.claim(),self.cfg,invoke=lambda *a:self.fail("stale model call"))["status"],"superseded")
        with self.assertRaises(ValueError):review_plan(self.project,self.head,self.base)
    def test_dependency_paths_never_generic_patch(self):
        for path in ("setup.py","requirements-dev.txt","requirements/test.in","GO.MOD","go.sum",
                     "build.gradle.kts","settings.gradle","Package.resolved","packages.config","Directory.Packages.props",
                     "uv.lock","package.json","service/Main.csproj","constraints.txt","environment.yaml"):
            with self.subTest(path=path),self.assertRaises(ValueError):check_path(path)
        self.assertEqual(check_path("src/thing.py"),"src/thing.py")
    def test_proposal_private_handle(self):
        task={"project":"fixture","id":1}
        data=b"fixture\n";manifest=persist(self.q.state,task,self.base,["actual.py"],data,{"actual.py":"x\n"})
        path=self.q.state/"proposals"/(manifest["digest"]+".patch")
        self.assertEqual(load_verified(self.q.state,manifest,"fixture"),data)
        path.chmod(0o644)
        with self.assertRaises(ValueError):load_verified(self.q.state,manifest,"fixture")
        path.chmod(0o600);hard=self.root/"hard";os.link(path,hard)
        with self.assertRaises(ValueError):load_verified(self.q.state,manifest,"fixture")
    def test_secret_input_blocked_before_model(self):
        (self.repo/"secret_fixture.txt").write_text("ghp_"+"A"*36+"\n")
        self.git("add",".");self.git("commit","-m","synthetic token")
        secret_head=self.git("rev-parse","HEAD")
        with self.assertRaisesRegex(ValueError,"Potential credential"):
            with snapshot(self.project,secret_head):self.fail("snapshot exposed credential")
        (self.repo/"secret_fixture.txt").unlink()
        (self.repo/".env").write_text("example=fixture\n")
        self.git("add","-A");self.git("commit","-m","synthetic env")
        with self.assertRaisesRegex(ValueError,"Credential-shaped"):
            with snapshot(self.project,self.git("rev-parse","HEAD")):self.fail("snapshot exposed credential path")
    def test_binary_candidate_rejected(self):
        (self.repo/"bun.lockb").write_bytes(b"\0\x01")
        self.git("add",".");self.git("commit","-m","binary fixture")
        with self.assertRaisesRegex(ValueError,"Binary"):
            review_plan(self.project,self.git("rev-parse","HEAD"),self.base)

    def test_project_snapshot_config_is_bounded_and_defaults_are_compatible(self):
        path=self.root/"config.json"
        raw={"state":str(self.q.state),"projects":[{"name":"fixture","path":str(self.repo)}]}
        def loaded():
            path.write_text(json.dumps(raw));path.chmod(0o600)
            return load(path).projects["fixture"]
        self.assertEqual((loaded().max_snapshot_mb,loaded().max_snapshot_files),(256,50_000))
        for key,maximum in (("max_snapshot_mb",2048),("max_snapshot_files",50_000)):
            for value in (1,maximum):
                raw["projects"][0][key]=value
                self.assertEqual(getattr(loaded(),key),value)
            for value in (True,False,0,-1,maximum+1,1.5,"1",None):
                raw["projects"][0][key]=value
                with self.subTest(key=key,value=value),self.assertRaises(ValueError):loaded()
            raw["projects"][0].pop(key)

    def test_each_project_limit_applies_before_analysis_and_proposal_dispatch(self):
        (self.repo/"large.txt").write_bytes(b"x"*(1024*1024))
        self.git("add",".");self.git("commit","-m","size fixture")
        head=self.git("rev-parse","HEAD");self.git("branch","-f","main",head)
        for limits in ({"max_snapshot_mb":1},{"max_snapshot_files":1}):
            project=replace(self.project,**limits)
            cfg=replace(self.cfg,projects={"fixture":project})
            for kind in ("manual","proposal"):
                payload={"kind":kind,"head":head}
                if kind=="proposal":payload["paths"]=["actual.py"]
                task={"id":1,"project":"fixture","role":"maintenance","title":"Fixture","payload":json.dumps(payload)}
                with self.subTest(limits=limits,kind=kind),self.assertRaisesRegex(ValueError,"Snapshot"):
                    run_analysis(task,cfg,invoke=lambda *a:self.fail("over-limit dispatch"))
        with snapshot(replace(self.project,max_snapshot_mb=2),head) as (_,tree):
            self.assertEqual((tree/"large.txt").stat().st_size,1024*1024)

    def test_storage_failure_leaves_no_snapshot_or_model_call(self):
        task={"id":1,"project":"fixture","role":"reviewer","title":"Fixture",
              "payload":json.dumps({"kind":"manual","head":self.head})}
        with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(ValueError,"storage"):
                run_analysis(task,self.cfg,invoke=lambda *a:self.fail("low-storage dispatch"))
        self.assertEqual(self.git("status","--porcelain"),"")
    def test_state_outside_checkout(self):
        with self.assertRaisesRegex(ValueError,"outside source and all Git checkouts"):
            Queue(self.repo/"state")
        self.assertFalse((self.repo/"state").exists())
    def test_removed_credential_is_blocked_in_diff(self):
        self.git("switch","main")
        (self.repo/"old.txt").write_text("ghp_"+"B"*36+"\n")
        self.git("add",".");self.git("commit","-m","synthetic credential fixture");base=self.git("rev-parse","HEAD")
        self.git("switch","-c","remove")
        (self.repo/"old.txt").unlink()
        (self.repo/"package.json").write_text('{"dependencies":{"fixture":"1.0.2"}}\n')
        self.git("add","-A");self.git("commit","-m","candidate");head=self.git("rev-parse","HEAD")
        packet,_=review_plan(self.project,head,base)
        enqueue_review(self.q,self.project,head,base,packet["plan_sha256"])
        with self.assertRaisesRegex(ValueError,"Potential credential"):
            run_analysis(self.q.claim(),self.cfg,invoke=lambda *a:self.fail("model input contained credential"))
if __name__=="__main__":unittest.main()
