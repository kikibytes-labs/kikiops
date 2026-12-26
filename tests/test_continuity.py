"""Process-level queue/recovery fixtures. No real agent, service or network."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import select
import sys
import tempfile
import unittest
from unittest.mock import patch
from kikiops.config import Config, Project, ROLES
from kikiops.controller import drain
from kikiops.dashboard import dashboard_status
from kikiops.github import sync
from kikiops.issues import sync_issues
from kikiops.runner import demo_runner
from kikiops.store import Queue, controller_lock

class ContinuityTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.q=Queue(self.root/"state")
        self.p=Project("sample",self.root/"repo","example/example","main",ROLES,"work","correctness")
        self.cfg=Config(self.q.state,{"sample":self.p},10,30,5,False)
    def tearDown(self):
        self.q.close()
        self.tmp.cleanup()
    def add(self,key,role="correctness",priority="P2",status="complete"):
        return self.q.enqueue("sample",role,key,priority,key,{"kind":"demo","demo_status":status})[0]
    def test_real_process_crash_preserves_work_and_reservation(self):
        first=self.add("abandoned",priority="P0")
        other=self.add("independent",role="maintenance")
        script="""
import sys,time
from pathlib import Path
from kikiops.store import Queue,controller_lock
q=Queue(Path(sys.argv[1]))
with controller_lock(q.state):
    task=q.claim(3)
    print(task["id"],flush=True)
    time.sleep(30)
"""
        proc=subprocess.Popen([sys.executable,"-c",script,str(self.q.state)],stdout=subprocess.PIPE,text=True)
        try:
            self.assertTrue(select.select([proc.stdout],[],[],5)[0],"Fixture did not acquire its lock")
            self.assertEqual(int(proc.stdout.readline()),first)
            with self.assertRaises(RuntimeError):
                with controller_lock(self.q.state):pass
        finally:
            proc.kill();proc.wait(timeout=3);proc.stdout.close()
        # The OS releases the lock, but the durable reservation survives.
        self.assertEqual(drain(self.q,self.cfg,lambda _:self.fail("unsafe replay"),live=True),(0,"paused"))
        self.assertEqual(self.q.usage_count(),1)
        self.assertTrue(self.q.snapshot()["recovery_pending"])
        with controller_lock(self.q.state):
            with self.assertRaises(ValueError):self.q.resume()
            self.q.resume(acknowledge_recovery=True)
        self.assertEqual(drain(self.q,self.cfg,demo_runner,live=True),(1,"queue exhausted"))
        self.assertEqual(self.q.usage_count(),2)
        self.assertEqual({r["id"]:r["status"] for r in self.q.snapshot()["tasks"]},{first:"interrupted",other:"complete"})
        self.assertEqual(self.q.snapshot()["controller_stop_reason"],"queue exhausted")
    def test_dynamic_work_and_blocked_roles(self):
        first=self.add("waiting",priority="P0",status="waiting_ci")
        seen=[]
        def runner(task):
            seen.append(task["id"])
            if task["id"]==first:
                # New work during an active task is automatically picked up.
                self.add("new maintenance","maintenance")
                self.add("new performance","performance")
            return demo_runner(task)
        self.assertEqual(drain(self.q,self.cfg,runner),(3,"queue exhausted"))
        self.assertEqual(len(set(seen)),3)
        self.assertEqual(self.q.snapshot()["counts"],{"complete":2,"waiting_ci":1})
        self.assertEqual(drain(self.q,self.cfg,runner),(0,"queue exhausted"))
    def test_reappearing_pr_is_only_revived_if_unstarted(self):
        pr={"number":1,"title":"Fixture","headRefOid":"a"*40,"baseRefOid":"b"*40,"baseRefName":"main","statusCheckRollup":[]}
        def poll(records):
            with patch("kikiops.github.gh_json",return_value=records):return sync(self.q,self.p)
        self.assertEqual(poll([pr]),1)
        self.assertEqual(poll([]),0)
        self.assertEqual(poll([pr]),1)
        self.assertEqual(poll([pr]),0)
        self.assertEqual(drain(self.q,self.cfg,demo_runner),(1,"queue exhausted"))
        self.assertEqual(poll([]),0)
        self.assertEqual(poll([pr]),0)
        self.assertEqual(self.q.snapshot()["counts"],{"complete":1})
    def test_reappearing_issue_is_revived(self):
        raw={"number":1,"title":"Fixture","body":"","state":"OPEN","labels":[{"name":"work"}]}
        def poll(records):
            with patch("kikiops.issues.gh_json",return_value=records),patch("kikiops.issues.remote_base",return_value="a"*40):
                return sync_issues(self.q,self.p)
        self.assertEqual(poll([raw]),1)
        self.assertEqual(poll([]),0)
        self.assertEqual(poll([raw]),1)
        self.assertEqual(poll([raw]),0)
        self.assertEqual(drain(self.q,self.cfg,demo_runner),(1,"queue exhausted"))
    def test_invalid_pr_list_does_not_apply_partial_intake(self):
        pr={"number":1,"title":"Fixture","headRefOid":"a"*40,"baseRefOid":"b"*40,"baseRefName":"main"}
        with patch("kikiops.github.gh_json",return_value=[pr,pr]):
            with self.assertRaises(ValueError):sync(self.q,self.p)
        self.assertFalse(self.q.snapshot()["counts"])
    def test_dashboard_keeps_active_work_visible(self):
        first=self.add("old")
        self.q.claim()
        for n in range(205):self.add(str(n))
        with controller_lock(self.q.state):view=dashboard_status(self.q.state)  # A live session holds the lock.
        self.assertEqual(view["tasks"][0]["id"],first)
        self.assertEqual(view["roles"],[{"role":"correctness","ready":205,"running":1,"waiting":0}])
    def test_unsafe_controller_lock_refused(self):
        path=self.q.state/"controller.lock";path.write_text("");path.chmod(0o644)
        with self.assertRaises(ValueError):
            with controller_lock(self.q.state):pass

if __name__=="__main__":unittest.main()
