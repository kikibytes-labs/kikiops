"""Deterministic tests; no real GitHub credential, CLI model, or launched service."""
from dataclasses import replace
import json
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch

from kikiops.config import Config, Project, ROLES, load
from kikiops.controller import drain, ingest
from kikiops.github import IntakeError
from kikiops.issues import sync_issues, fresh_issue
from kikiops.runner import demo_runner
from kikiops.service import build_plan, save_plan
from kikiops.store import Queue

HEAD = "a" * 40
NEW_HEAD = "b" * 40


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.q = Queue(self.root / "state")
        self.project = Project("sample", self.root/"repo", "example/example", "main", ROLES,
                               "automation-ready", "correctness", "P1")
        self.cfg = Config(self.q.state, {"sample":self.project}, 1, 30, 5, True,
                          allow_existing_chatgpt_usage=True, daily_max_jobs=3, background_enabled=True)

    def tearDown(self):
        self.q.close()
        self.tmp.cleanup()

    def issue(self, number=1, **extra):
        return {"number":number,"title":"Synthetic issue","body":"Fixture content",
                "labels":[{"name":"automation-ready"}],"state":"OPEN",**extra}

    def sync(self, records, head=HEAD):
        with patch("kikiops.issues.gh_json",return_value=records), patch("kikiops.issues.remote_base",return_value=head):
            return sync_issues(self.q,self.project)

    def add(self,key,status="complete"):
        self.q.enqueue("sample","correctness",key,"P2",key,{"kind":"demo","demo_status":status})

    def test_label_opt_in_and_no_issue_text_persistence(self):
        with patch("kikiops.issues.gh_json") as read:
            self.assertEqual(sync_issues(self.q,replace(self.project,issue_label=None)),0)
            read.assert_not_called()
        self.assertEqual(self.sync([self.issue()]),1)
        self.assertEqual(self.sync([self.issue()]),0)
        s=json.dumps(self.q.snapshot())
        self.assertNotIn("Synthetic issue",s)
        self.assertNotIn("Fixture content",s)

    def test_issue_intake_survives_base_advance_without_repeat_after_complete(self):
        self.sync([self.issue()])
        task=self.q.claim()
        self.q.finish(task["id"],"complete",{"summary":"done"})
        with patch("kikiops.issues.gh_json",return_value=[self.issue()]), patch("kikiops.issues.remote_base") as base:
            self.assertEqual(sync_issues(self.q,self.project),0)
            base.assert_not_called()
        self.assertEqual(self.q.snapshot()["counts"],{"complete":1})

    def test_change_closure_and_stale_ready_head(self):
        self.assertEqual(self.sync([self.issue(),self.issue(2)]),2)
        self.assertEqual(self.sync([self.issue(body="Changed")],NEW_HEAD),1)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":1,"superseded":2})
        self.assertEqual(self.sync([self.issue(body="Changed")],HEAD),1)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":1,"superseded":3})

    def test_credential_pattern_blocks_input_without_logging_text(self):
        suspicious="ghp_"+"A"*36
        self.assertEqual(self.sync([self.issue(body=suspicious)]),0)
        self.assertEqual(self.sync([self.issue(body=suspicious)]),0)
        snapshot=self.q.snapshot()
        self.assertEqual(len(snapshot["events"]),1)
        self.assertNotIn(suspicious,json.dumps(snapshot))
        self.assertEqual(snapshot["counts"],{})

    def test_fresh_issue_checks_label_text_and_remote_base(self):
        self.sync([self.issue()])
        payload=json.loads(self.q.claim()["payload"])
        with patch("kikiops.issues.gh_json",return_value=self.issue()), patch("kikiops.issues.remote_base",return_value=HEAD):
            self.assertIsNotNone(fresh_issue(self.project,payload))
        with patch("kikiops.issues.gh_json",return_value=self.issue(body="Updated")):
            self.assertIsNone(fresh_issue(self.project,payload))
        with patch("kikiops.issues.gh_json",return_value=self.issue()), patch("kikiops.issues.remote_base",return_value=NEW_HEAD):
            self.assertIsNone(fresh_issue(self.project,payload))
        with patch("kikiops.issues.gh_json",return_value=self.issue(labels=[])):
            self.assertIsNone(fresh_issue(self.project,payload))

    def test_independent_source_survives_intake_failure(self):
        project2=replace(self.project,name="other",issue_label=None)
        cfg=replace(self.cfg,projects={"sample":self.project,"other":project2})
        def read(queue,project):
            if project.name=="sample":
                raise IntakeError("unavailable")
            queue.enqueue("other","reviewer","other","P2","Other review",{"kind":"demo"})
            return 1
        with patch("kikiops.controller.sync",side_effect=read) as pr, patch("kikiops.controller.sync_issues",return_value=0):
            count,blocked=ingest(self.q,cfg)
            self.assertEqual(count,1)
            self.assertEqual(blocked,{("sample","pr")})
            ingest(self.q,cfg,blocked)
            self.assertEqual(pr.call_count,3)
        self.assertEqual(drain(self.q,replace(cfg,max_jobs=2),demo_runner),(1,"queue exhausted"))
        self.assertEqual(self.q.snapshot()["counts"],{"complete":1})

    def test_intake_quota_halts_before_dispatch(self):
        self.add("already queued")
        with patch("kikiops.controller.sync",side_effect=IntakeError("quota",quota=True)), patch("kikiops.controller.sync_issues") as issues:
            self.assertEqual(drain(self.q,self.cfg,lambda t:self.fail("unexpected dispatch"),live=True,intake=True),(0,"intake quota blocked"))
            issues.assert_not_called()
        self.assertTrue(self.q.snapshot()["paused"])

    def test_background_continues_after_waits_and_idle_until_durable_cap(self):
        self.add("one","waiting_ci")
        self.add("two","waiting_owner")
        sleeps=[]
        def arrive(seconds):
            sleeps.append(seconds)
            if len(sleeps)==1:
                self.assertEqual(self.q.snapshot()["controller_state"],"idle")
                self.add("three")
                self.add("four")
            else:
                self.assertEqual(self.q.snapshot()["controller_state"],"budget_wait")
                self.assertFalse(self.q.snapshot()["paused"])
                self.q.pause("Operator stopped acceptance")
        self.assertEqual(drain(self.q,self.cfg,demo_runner,live=True,watch=True,background=True,sleep=arrive),(3,"paused"))
        self.assertEqual(sleeps,[5,5])
        self.assertEqual(self.q.snapshot()["counts"],{"complete":1,"ready":1,"waiting_ci":1,"waiting_owner":1})
        self.assertEqual(self.q.snapshot()["controller_state"],"stopped")
        self.q.close()
        self.q=Queue(self.cfg.state)
        self.q.resume()
        self.assertEqual(drain(self.q,self.cfg,lambda t:self.fail("budget reset"),live=True),
                         (0,"model allowance exhausted"))
        self.assertEqual(self.q.usage_count(),3)
        self.assertFalse(self.q.snapshot()["paused"])

    def test_background_requires_opt_in(self):
        self.add("pending")
        with self.assertRaises(ValueError):
            drain(self.q,replace(self.cfg,background_enabled=False),demo_runner,watch=True,live=True,background=True)
        self.assertEqual(self.q.snapshot()["counts"],{"ready":1})

    def test_all_sources_blocked_still_processes_existing_ready_work(self):
        self.add("pending")
        with patch("kikiops.controller.sync",side_effect=IntakeError("unavailable")),patch("kikiops.controller.sync_issues",side_effect=IntakeError("unavailable")):
            self.assertEqual(drain(self.q,self.cfg,demo_runner,watch=True,live=True,background=True,intake=True,sleep=lambda t:self.fail("unexpected idle")),(1,"all intake sources blocked"))

    def test_service_plan_is_explicit_private_and_not_restartable(self):
        source=self.root/"source"; source.mkdir()
        config=self.root/"config.json"
        config.write_text("{}");config.chmod(0o600)
        opts={"source":source,"python":sys.executable,"tool_paths":["/usr/bin/git","/usr/local/bin/gh","/usr/local/bin/codex"]}
        plan=plistlib.loads(plistlib.dumps(build_plan(self.cfg,config,**opts)))
        self.assertEqual(plan["ProgramArguments"][-5:],["run","--live","--watch","--sync","--background"])
        self.assertFalse(plan["KeepAlive"])
        self.assertNotIn("StartInterval",plan)
        self.assertNotIn("StartCalendarInterval",plan)
        self.assertEqual(plan["Umask"],0o077)
        self.assertEqual(set(plan["EnvironmentVariables"]),{"PATH"})
        with self.assertRaises(ValueError):build_plan(replace(self.cfg,background_enabled=False),config,**opts)
        config.chmod(0o644)
        with self.assertRaises(ValueError):build_plan(self.cfg,config,**opts)
        with patch("kikiops.service.sys.platform","linux"),self.assertRaises(ValueError):
            save_plan(self.cfg,config)

    def test_config_default_off_and_invalid_issue_role(self):
        path=self.root/"config.json"
        raw={"state":str(self.q.state),"projects":[{"name":"sample","path":str(self.project.path),"repository":"example/example"}]}
        path.write_text(json.dumps(raw));path.chmod(0o600)
        self.assertFalse(load(path).background_enabled)
        self.assertIsNone(load(path).projects["sample"].issue_label)
        raw["background_enabled"]=True
        path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(path)
        raw.update(background_enabled=False)
        raw["projects"][0].update(issue_label="automation-ready",issue_role="reviewer")
        path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(path)


if __name__=="__main__":unittest.main()
