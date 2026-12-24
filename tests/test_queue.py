import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from kikiops.config import Config, Project, ROLES, load, skill
from kikiops.controller import drain
from kikiops.runner import Pause, demo_runner, validate
from kikiops.store import Queue, controller_lock
from kikiops.github import sync, fresh

class QueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.q=Queue(self.root/"state")
        self.project=Project("test",self.root/"repo","example/example","main",ROLES)
        self.cfg=Config(self.q.state,{"test":self.project},10,30,5,False)
    def tearDown(self):
        self.q.close();self.tmp.cleanup()
    def add(self,key,priority="P2",status="complete"):
        return self.q.enqueue("test","reviewer",key,priority,key,{"kind":"demo","demo_status":status})
    def test_continues_past_ci_and_owner(self):
        self.add("wait-ci","P0","waiting_ci")
        self.add("wait-owner","P1","waiting_owner")
        self.add("other")
        self.add("other2")
        self.assertEqual(drain(self.q,self.cfg,demo_runner),(4,"queue exhausted"))
        self.assertEqual(self.q.snapshot()["counts"],{"complete":2,"waiting_ci":1,"waiting_owner":1})
        self.assertEqual(drain(self.q,self.cfg,demo_runner),(0,"queue exhausted"))
    def test_priority(self):
        self.add("third","P3");p0,_=self.add("first","P0");self.add("second","P1")
        self.assertEqual(self.q.claim()["id"],p0)
    def test_dedupe(self):
        a=self.add("same");b=self.add("same")
        self.assertEqual(a[0],b[0]);self.assertFalse(b[1])
    def test_recovery_no_replay(self):
        i,_=self.add("crash")
        self.q.claim(); self.q.close();self.q=Queue(self.root/"state")
        self.assertEqual(drain(self.q,self.cfg,demo_runner),(0,"queue exhausted"))
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1})
        self.q.retry(i)
        self.assertEqual(drain(self.q,self.cfg,demo_runner)[0],1)
    def test_one_controller(self):
        with controller_lock(self.q.state):
            with self.assertRaises(RuntimeError):
                with controller_lock(self.q.state):pass
    def test_quota_pauses_entire_queue(self):
        self.add("a");self.add("b")
        def stop(_):raise Pause("quota")
        self.assertEqual(drain(self.q,self.cfg,stop),(1,"paused"))
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1,"ready":1})
        self.assertEqual(drain(self.q,self.cfg,demo_runner),(0,"paused"))
    def test_job_cap(self):
        for n in range(3):self.add(str(n))
        cfg=Config(self.q.state,self.cfg.projects,2,30,5,False)
        self.assertEqual(drain(self.q,cfg,demo_runner),(2,"job cap reached"))
        self.assertEqual(self.q.snapshot()["counts"],{"complete":2,"ready":1})
    def test_invalid_result_does_not_hold_queue(self):
        self.add("invalid");self.add("valid")
        def runner(t):return {"status":"complete"} if t["title"]=="invalid" else demo_runner(t)
        self.assertEqual(drain(self.q,self.cfg,runner)[0],2)
        self.assertEqual(self.q.snapshot()["counts"],{"complete":1,"failed":1})
    def test_excluded_project_fails_closed(self):
        self.q.enqueue("unknown","reviewer","x","P2","x",{})
        def must_not_run(_):self.fail("unapproved project")
        self.assertEqual(drain(self.q,self.cfg,must_not_run)[0],1)
        self.assertEqual(self.q.snapshot()["counts"],{"failed":1})
    def test_shas_and_status_transition(self):
        pr={"number":1,"title":"change","url":"https://example.invalid/1","headRefName":"branch","headRefOid":"a"*40,
            "baseRefName":"main","baseRefOid":"b"*40,"isDraft":False,"author":{"login":"worker"},"mergeable":"MERGEABLE",
            "reviewDecision":"","statusCheckRollup":[{"name":"test","status":"IN_PROGRESS","conclusion":""}]}
        with patch("kikiops.github.gh_json",return_value=[pr]):
            self.assertEqual(sync(self.q,self.project),1)
            self.assertEqual(sync(self.q,self.project),0)
        pr["statusCheckRollup"][0]["status"]="COMPLETED"
        pr["statusCheckRollup"][0]["conclusion"]="SUCCESS"
        with patch("kikiops.github.gh_json",return_value=[pr]):
            self.assertEqual(sync(self.q,self.project),1)
            self.assertEqual(self.q.snapshot()["counts"],{"ready":1,"superseded":1})
        with patch("kikiops.github.gh_json",return_value=[]):
            self.assertEqual(sync(self.q,self.project),0)
            self.assertEqual(self.q.snapshot()["counts"],{"superseded":2})
    def test_git_pr_fresh_checks_closed(self):
        from kikiops.github import normalize
        pr={"number":1,"headRefOid":"a"*40,"baseRefOid":"b"*40}
        with patch("kikiops.github.gh_json",return_value={**pr,"state":"CLOSED"}):
            self.assertFalse(fresh(self.project,normalize(pr)))
    def test_skill_not_arbitrary_file(self):
        self.assertIn("Independent reviewer",skill("reviewer"))
        with self.assertRaises(ValueError):skill("../../private")
    def test_config_disallows_overlapping_state(self):
        f=self.root/"config.json"
        f.write_text(json.dumps({"state":str(self.root/"repo"/"state"),"projects":[{"name":"test","path":str(self.root/"repo")}]}));f.chmod(0o600)
        with self.assertRaises(ValueError):load(f)
    def test_named_builtin_playbooks(self):
        from kikiops.config import SKILL_FILES
        self.assertEqual(set(SKILL_FILES),set(ROLES))
        for role,filename in SKILL_FILES.items():
            content=skill(role)
            self.assertIn("name: "+filename.removesuffix(".md"),content)
            self.assertIn("Public reference basis",content)
            self.assertGreater(len(content.split()),400)
    def test_custom_skill_requires_explicit_review(self):
        f=self.root/"config.json"; (self.root/"skills").mkdir()
        (self.root/"skills"/"generic.md").write_text("Generic test strategy.");(self.root/"skills"/"generic.md").chmod(0o600)
        raw={"state":str(self.root/"state"),"include_generic_skills":{"reviewer":"generic.md"}}
        f.write_text(json.dumps(raw));f.chmod(0o600)
        with self.assertRaises(ValueError):load(f)
        raw["generic_skills_reviewed"]=True; f.write_text(json.dumps(raw))
        self.assertIn("Generic test strategy",skill("reviewer",load(f).extra_skills))
        raw["include_generic_skills"]["reviewer"]="../generic.md";f.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(f)
    def test_invalid_model_risk(self):
        result=demo_runner({"payload":"{}","title":"hi"})
        result["risk"]="SAFE"
        with self.assertRaises(ValueError):validate(result)
if __name__=="__main__":unittest.main()
