"""Durable integration coordination; all remote observations are synthetic."""
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import unittest
from unittest.mock import patch

from kikiops.config import Project, ROLES
from kikiops.store import Queue
from kikiops import merge_train as train

BASE="a"*40
HEAD="b"*40
NEXT="c"*40
OTHER="d"*40


class MergeTrainTest(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state=Path(self.temp.name)/"state"
        self.q=Queue(self.state)
        self.addCleanup(self.q.close)
        self.q.db.executescript(train.SCHEMA)
        self.project=Project("example",Path("/fixture/repo"),"example/example","main",ROLES)
        self.base=BASE
        self.heads={1:HEAD,2:NEXT,3:OTHER,4:HEAD}
        self.states={i:"OPEN" for i in self.heads}

    def observation(self,project,number):
        return {"state":self.states[number],"head":self.heads[number],
                "base":self.base,"reported_pr_base":self.base}

    def enqueue(self,n,priority="P2",project=None):
        return train.enqueue(self.q,project or self.project,n,self.heads[n],priority,
            preflight_acknowledged=True,observer=self.observation)["ticket"]

    def reserve(self):
        return train.reserve(self.q,self.project,observer=self.observation)

    def test_priority_fifo_and_no_preemption(self):
        first=self.enqueue(1)
        self.enqueue(2,"P1")
        self.enqueue(3,"P1")
        self.assertEqual(self.reserve()["ticket"]["pr"],2)
        self.enqueue(4,"P0")
        self.assertEqual(self.reserve()["ticket"]["pr"],2)
        active=train.list_train(self.q,self.project)["entries"][0]
        train.release(self.q,self.project,active["id"],active["revision"],"preempted")
        self.assertEqual(self.reserve()["ticket"]["pr"],4)
        self.assertEqual(first["status"],"queued")

    def test_persistent_slot_alias_separate_target_and_worker_progress(self):
        self.enqueue(1)
        original=self.reserve()["ticket"]
        other=Queue(self.state)
        self.addCleanup(other.close)
        alias=Project("alias",Path("/fixture/alias"),"EXAMPLE/Example","main",ROLES)
        with patch("kikiops.merge_train.observe",side_effect=AssertionError("no new remote read")):
            self.assertEqual(train.reserve(other,alias)["ticket"],original)
        project=Project("release",Path("/fixture/release"),"example/example","release",ROLES)
        self.enqueue(2,project=project)
        second=train.reserve(other,project,observer=self.observation)["ticket"]
        self.assertNotEqual(second["id"],original["id"])
        self.q.enqueue("example","correctness","independent","P1","Investigate unrelated bug",{"kind":"demo"})
        self.assertEqual(self.q.claim()["role"],"correctness")
        self.assertEqual(train.list_train(self.q,self.project)["entries"][0],original)

    def test_dedupe_and_require_explicit_acknowledgment(self):
        original=self.enqueue(1)
        self.assertEqual(self.enqueue(1),original)
        with self.assertRaises(ValueError):self.enqueue(1,"P1")
        with self.assertRaises(ValueError):
            train.enqueue(self.q,self.project,2,NEXT,"P1",observer=self.observation)
        self.heads[1]=OTHER
        with self.assertRaises(ValueError):self.enqueue(1)
        with self.assertRaises(ValueError):self.reserve()
        self.assertEqual(train.list_train(self.q,self.project)["entries"][0],original)

    def test_base_moves_holds_slot_until_explicit_rebind_or_release(self):
        self.enqueue(1)
        active=self.reserve()["ticket"]
        self.base=NEXT
        self.heads[1]=OTHER
        observation=train.inspect_slot(self.q,self.project,observer=self.observation)
        self.assertEqual(observation["status"],"changed_requires_review")
        self.assertFalse(observation["merge_authorized"])
        self.assertEqual(self.reserve()["ticket"],active)
        with self.assertRaises(ValueError):
            train.rebind(self.q,self.project,active["id"],active["revision"],OTHER,NEXT,observer=self.observation)
        new=train.rebind(self.q,self.project,active["id"],active["revision"],OTHER,NEXT,
            acknowledge_invalidated=True,observer=self.observation)["ticket"]
        self.assertEqual(new["base"],NEXT)
        self.assertEqual(new["head"],OTHER)
        self.assertEqual(new["revision"],active["revision"]+1)
        with self.assertRaises(ValueError):
            train.release(self.q,self.project,active["id"],active["revision"],"deferred")
        self.assertEqual(train.inspect_slot(self.q,self.project,observer=self.observation)["status"],"current_observation")

    def test_merged_requires_exact_remote_head(self):
        self.enqueue(1)
        active=self.reserve()["ticket"]
        with self.assertRaises(ValueError):
            train.release(self.q,self.project,active["id"],active["revision"],"merged",observer=self.observation)
        self.states[1]="MERGED"
        self.heads[1]=OTHER
        with self.assertRaises(ValueError):
            train.release(self.q,self.project,active["id"],active["revision"],"merged",observer=self.observation)
        self.heads[1]=HEAD
        released=train.release(self.q,self.project,active["id"],active["revision"],"merged",observer=self.observation)
        self.assertFalse(released["merge_authorized"])
        self.assertFalse(released["ci_triggered"])
        self.assertEqual(train.list_train(self.q,self.project)["entries"],[])
        self.assertEqual(train.ticket(self.q,self.project,active["id"])["outcome"],"merged")

    def test_compare_after_remote_read_prevents_double_reservation(self):
        self.enqueue(1)
        other=Queue(self.state)
        self.addCleanup(other.close)
        def racing(project,n):
            train.reserve(other,project,observer=self.observation)
            return self.observation(project,n)
        with self.assertRaisesRegex(ValueError,"queue changed"):
            train.reserve(self.q,self.project,observer=racing)
        entries=train.list_train(self.q,self.project)["entries"]
        self.assertEqual(sum(r["status"]=="reserved" for r in entries),1)

    def test_new_higher_priority_during_observation_never_reserves_old_ticket(self):
        self.enqueue(1)
        def racing(project,n):
            self.enqueue(2,"P0")
            return self.observation(project,n)
        with self.assertRaisesRegex(ValueError,"queue changed"):
            train.reserve(self.q,self.project,observer=racing)
        self.assertEqual(self.reserve()["ticket"]["pr"],2)

    def test_observation_detects_base_race_and_wrong_target(self):
        raw={"number":1,"state":"OPEN","headRefOid":HEAD,"baseRefOid":BASE,
             "baseRefName":"main","isDraft":True,"statusCheckRollup":[]}
        bases=iter([BASE,NEXT])
        with self.assertRaisesRegex(ValueError,"target moved"):
            train.observe(self.project,1,reader=lambda *a:raw,base_reader=lambda *a:next(bases))
        with self.assertRaises(ValueError):
            train.observe(self.project,1,reader=lambda *a:{**raw,"baseRefName":"other"},base_reader=lambda *a:BASE)

    def test_reported_green_cannot_authorize_merge(self):
        raw={"number":1,"state":"OPEN","headRefOid":HEAD,"baseRefOid":BASE,
             "baseRefName":"main","isDraft":False,"potentialMergeCommit":{"oid":OTHER},
             "statusCheckRollup":[{"status":"COMPLETED","conclusion":"SUCCESS"}]}
        observation=train.observe(self.project,1,reader=lambda *a:raw,base_reader=lambda *a:BASE)
        self.assertEqual(observation["reported_check_counts"],{"passed":1})
        self.assertFalse(observation["required_checks_verified"])

    def test_failed_observation_never_changes_queue(self):
        self.enqueue(1)
        def unavailable(*a):raise RuntimeError("read unavailable")
        with self.assertRaises(RuntimeError):train.reserve(self.q,self.project,observer=unavailable)
        self.assertEqual(train.list_train(self.q,self.project)["entries"][0]["status"],"queued")

    def test_cli_end_to_end_with_read_only_github_transport(self):
        # Exercise CLI parsing, private config, database reopening and the real
        # remote-observation adapter with deterministic responses at its boundary.
        from kikiops.cli import main
        root=Path(self.temp.name)
        repo=root/"fixture-repo";repo.mkdir()
        config=root/"config.json"
        config.write_text(json.dumps({"state":str(self.state),"projects":[{
            "name":"example","path":str(repo),"repository":"example/example","roles":["reviewer"]}]}))
        config.chmod(0o600)
        calls=[]
        def remote(args):
            calls.append(args)
            if args[:2]==["api","--hostname"]:
                self.assertEqual(args,["api","--hostname","github.com","repos/example/example/git/ref/heads/main"])
                return {"object":{"sha":self.base}}
            self.assertEqual(args[:2],["pr","view"])
            n=int(args[2]);self.assertEqual(args[3:5],["--repo","github.com/example/example"])
            return {"number":n,"state":self.states[n],"headRefOid":self.heads[n],"baseRefOid":self.base,
                    "baseRefName":"main","isDraft":False,"statusCheckRollup":[],"mergeable":"MERGEABLE"}
        def cli(*args,success=True):
            out,err=StringIO(),StringIO()
            with redirect_stdout(out),redirect_stderr(err):
                code=main(["--config",str(config),"merge-train","example",*args])
            self.assertEqual(code,0 if success else 1,err.getvalue())
            return json.loads(out.getvalue()) if success else err.getvalue()
        with patch("kikiops.issues.gh_json",side_effect=remote),patch("kikiops.review_evidence.gh_json",side_effect=remote):
            self.assertEqual(cli("status")["entries"],[])
            self.assertEqual(calls,[])
            cli("enqueue","1","--head",HEAD,"--priority","P2","--acknowledge-preflight")
            cli("enqueue","2","--head",NEXT,"--priority","P1","--acknowledge-preflight")
            active=cli("reserve")["ticket"]
            self.assertEqual(active["pr"],2)
            before=len(calls)
            self.assertEqual(cli("reserve")["ticket"],active)
            self.assertEqual(len(calls),before)
            self.base=OTHER
            self.assertEqual(cli("inspect")["status"],"changed_requires_review")
            self.assertIn("External merge",cli("release",str(active["id"]),"--revision",str(active["revision"]),"--outcome","merged",success=False))
            self.states[2]="MERGED"
            released=cli("release",str(active["id"]),"--revision",str(active["revision"]),"--outcome","merged")
            self.assertFalse(released["merge_authorized"])
            self.assertEqual(cli("reserve")["ticket"]["pr"],1)
        self.assertTrue(calls)

    def test_demo_refuses_integration_only_state_before_any_fixture_task(self):
        from kikiops.cli import main
        state=Path(self.temp.name)/"kikiops-demo"
        demo=Queue(state)
        self.addCleanup(demo.close)
        demo.db.executescript(train.SCHEMA)
        ticket=train.enqueue(demo,self.project,1,HEAD,"P1",preflight_acknowledged=True,
                             observer=self.observation)["ticket"]
        for release in (False,True):
            if release:train.release(demo,self.project,ticket["id"],ticket["revision"],"withdrawn")
            before=demo.snapshot()
            out,err=StringIO(),StringIO()
            with redirect_stdout(out),redirect_stderr(err):
                self.assertEqual(main(["demo","--state",str(state)]),1)
            self.assertIn("fixture-only state",err.getvalue())
            self.assertEqual(demo.snapshot(),before)

if __name__=="__main__":unittest.main()
