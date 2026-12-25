"""Read-only revision preparation with disposable local Git fixtures."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from kikiops.config import Config, Project, ROLES, load
from kikiops.revisions import prepared_project, fetch_exact
from kikiops.runner import git, run_analysis, demo_runner
from kikiops.github import normalize
from kikiops.store import Queue


class RevisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        self.exec("init","-q","-b","main",cwd=self.repo)
        (self.repo/"source.py").write_text("value = 1\n")
        self.exec("add",".",cwd=self.repo)
        self.commit("base")
        self.base=git(self.repo,"rev-parse","HEAD").decode().strip()
        self.local=self.root/"local"
        self.exec("clone","-q",str(self.repo),str(self.local),cwd=self.root)
        self.exec("checkout","-qb","change",cwd=self.repo)
        (self.repo/"source.py").write_text("value = 2\n")
        self.exec("add",".",cwd=self.repo)
        self.commit("head")
        self.head=git(self.repo,"rev-parse","HEAD").decode().strip()
        self.q=Queue(self.root/"state")
        self.project=Project("sample",self.local,"example/example","main",ROLES,fetch_missing_revisions=True)
        self.cfg=Config(self.q.state,{"sample":self.project},5,30,5,True,allow_existing_chatgpt_usage=True)

    def tearDown(self):
        self.q.close();self.tmp.cleanup()

    def exec(self,*args,cwd):
        subprocess.run(["git",*args],cwd=cwd,check=True,capture_output=True)

    def commit(self,msg):
        self.exec("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm",msg,cwd=self.repo)

    def fetch_fixture(self,path,repository,revisions):
        self.assertEqual(repository,"example/example")
        self.assertEqual(set(revisions),{self.base,self.head})
        self.exec("init","--bare","--template=",str(path),cwd=self.root)
        self.exec("fetch","--no-tags","--no-write-fetch-head",str(self.repo),*revisions,cwd=path)

    def test_local_objects_preferred_no_fetch(self):
        with prepared_project(self.project,self.q.state,[self.base],fetch=lambda *a:self.fail("remote fetch")) as project:
            self.assertEqual(project.path,self.local)

    def test_no_opt_in_no_fetch(self):
        with self.assertRaises(ValueError):
            with prepared_project(replace(self.project,fetch_missing_revisions=False),self.q.state,[self.head],fetch=lambda *a:self.fail("remote fetch")):pass

    def test_state_storage_preflight_blocks_remote_acquisition(self):
        with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(ValueError,"storage"):
                with prepared_project(self.project,self.q.state,[self.head],fetch=lambda *a:self.fail("low-space fetch")):pass
        self.assertEqual(list(self.q.state.glob("revision-*")),[])

    def test_exact_missing_commits_prepared_without_managed_clone_mutation(self):
        before=git(self.local,"show-ref")
        with prepared_project(self.project,self.q.state,[self.head,self.base],complete_history=True,fetch=self.fetch_fixture) as prepared:
            temp=prepared.path
            self.assertTrue(temp.is_dir())
            self.assertEqual(git(temp,"rev-parse","--is-bare-repository").strip(),b"true")
            diff=git(temp,"diff",f"{self.base}...{self.head}")
            self.assertIn(b"+value = 2",diff)
            self.assertEqual(git(self.local,"show-ref"),before)
        self.assertFalse(temp.exists())
        self.assertEqual(git(self.local,"show-ref"),before)
        self.assertEqual(git(self.local,"status","--porcelain"),b"")
        with self.assertRaises(ValueError):git(self.local,"rev-parse","--verify",self.head+"^{commit}")

    def test_exact_commit_absence_fails_and_cleans_up(self):
        def no_revisions(path,repo,revisions):
            self.exec("init","--bare",str(path),cwd=self.root)
        with self.assertRaises(ValueError):
            with prepared_project(self.project,self.q.state,[self.head],fetch=no_revisions):pass
        self.assertEqual(list(self.q.state.glob("revision-*")),[])

    def test_pr_runner_uses_isolated_snapshot(self):
        evidence=normalize({"number":2,"headRefOid":self.head,"baseRefOid":self.base,"baseRefName":"main"})
        task={"id":1,"project":"sample","role":"reviewer","title":"Review fixture",
              "payload":json.dumps({"kind":"pr","repository":"example/example","evidence":evidence})}
        def invoke(config,root,tree,schema,prompt):
            self.assertEqual((tree/"source.py").read_text(),"value = 2\n")
            self.assertIn("+value = 2",prompt)
            return demo_runner(task)
        from kikiops import runner
        def prepare(*args,**kwargs):
            return prepared_project(*args,**kwargs,fetch=self.fetch_fixture)
        with patch.object(runner,"prepared_project",side_effect=prepare),patch.object(runner,"fresh",return_value=True) as fresh:
            self.assertEqual(run_analysis(task,self.cfg,invoke=invoke)["status"],"complete")
            self.assertEqual(fresh.call_count,3)
        self.assertEqual(list(self.q.state.glob("revision-*")),[])
        self.assertEqual(git(self.local,"rev-parse","HEAD").decode().strip(),self.base)

    def test_stale_after_acquisition_does_not_invoke_model(self):
        from kikiops import runner
        evidence=normalize({"number":2,"headRefOid":self.head,"baseRefOid":self.base,"baseRefName":"main"})
        task={"id":1,"project":"sample","role":"reviewer","title":"Review fixture",
              "payload":json.dumps({"kind":"pr","repository":"example/example","evidence":evidence})}
        def prepare(*args,**kwargs):
            return prepared_project(*args,**kwargs,fetch=self.fetch_fixture)
        with patch.object(runner,"fresh",side_effect=[True,False]),patch.object(runner,"prepared_project",side_effect=prepare):
            report=run_analysis(task,self.cfg,invoke=lambda *a:self.fail("stale evidence used"))
        self.assertEqual(report["status"],"superseded")
        self.assertEqual(list(self.q.state.glob("revision-*")),[])

    def test_remote_command_is_scope_restricted_and_sanitized(self):
        class Proc:
            returncode=0
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def communicate(self,timeout):return None,b""
        with patch.dict(os.environ,{"GH_TOKEN":"fixture","OPENAI_API_KEY":"fixture","GIT_CONFIG_COUNT":"1"}),patch("kikiops.revisions.subprocess.Popen",return_value=Proc()) as process:
            fetch_exact(self.q.state/"fixture.git","example/example",[self.head,self.base])
        self.assertEqual(process.call_count,2)
        command=process.call_args.args[0]
        env=process.call_args.kwargs["env"]
        self.assertIn("https://github.com/example/example.git",command)
        self.assertEqual(command[-2:],[self.head,self.base])
        self.assertIn("--no-write-fetch-head",command)
        self.assertIn("--no-tags",command)
        self.assertNotIn("--depth",command)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"],"0")
        self.assertNotIn("GH_TOKEN",env)
        self.assertNotIn("OPENAI_API_KEY",env)
        self.assertNotIn("GIT_CONFIG_COUNT",env)

    def test_commit_read_is_bounded_and_brings_no_trees_files_or_history(self):
        from kikiops import revisions
        self.exec("config","uploadpack.allowFilter","true",cwd=self.repo)
        self.exec("config","uploadpack.allowAnySHA1InWant","true",cwd=self.repo)
        real=subprocess.Popen;stored=[]
        def local(command,**kwargs):
            # Same command and limits, with the one GitHub address replaced by the fixture.
            command=[("file://"+str(self.repo)) if c.startswith("https://github.com/") else c.replace("protocol.https","protocol.file") for c in command]
            stored.append(command);return real(command,**kwargs)
        folder=self.root/"private";folder.mkdir()
        with patch("kikiops.revisions.subprocess.Popen",side_effect=local):
            raw=revisions.fetch_commits(folder,"example/example",[self.head,self.base],limit=4096)
            for sha,data in zip((self.head,self.base),raw):
                self.assertEqual(data,subprocess.check_output(["git","-C",str(self.repo),"cat-file","commit",sha]))
            fetch_exact(folder/"kept.git","example/example",[self.head],commits_only=True)
            kinds=subprocess.check_output(["git","-C",str(folder/"kept.git"),"cat-file","--batch-all-objects","--batch-check=%(objecttype)"]).split()
            self.assertEqual(kinds,[b"commit"])
            with self.assertRaisesRegex(ValueError,"bounded"):revisions.fetch_commits(folder,"example/example",[self.head],limit=10)
            with patch("kikiops.revisions.MAX_COMMIT_PACK",16),self.assertRaises(RuntimeError):
                revisions.fetch_commits(folder,"example/example",[self.head],limit=4096)
        self.assertEqual([p.name for p in folder.iterdir()],["kept.git"])

    def test_config_requires_explicit_optional_read(self):
        cfg=self.root/"config.json"
        raw={"state":str(self.q.state),"projects":[{"name":"sample","path":str(self.local)}]}
        cfg.write_text(json.dumps(raw));cfg.chmod(0o600)
        self.assertFalse(load(cfg).projects["sample"].fetch_missing_revisions)
        raw["projects"][0]["fetch_missing_revisions"]=True
        cfg.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(cfg)


if __name__=="__main__":unittest.main()
