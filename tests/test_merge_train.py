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

class ReservedAssessmentTest(unittest.TestCase):
    """The integration gate owns real durable state; only remote boundaries are fixtures."""
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state=Path(self.temp.name)/"state"
        self.q=Queue(self.state)
        self.addCleanup(self.q.close)
        self.q.db.executescript(train.SCHEMA)
        self.project=Project("example",Path("/fixture/repo"),"example/example","main",ROLES)
        self.observed={"state":"OPEN","head":HEAD,"base":BASE,
                       "reported_pr_base":BASE,"reported_candidate":NEXT}
        self.calls=[]

    def observe(self,project,number):
        self.assertEqual((project,number),(self.project,1))
        self.calls.append("observe")
        return dict(self.observed)

    def report(self,project,number):
        self.assertEqual((project,number),(self.project,1))
        self.calls.append("assess")
        return {"repository":"example/example","pr":1,"head":HEAD,"base":BASE,
                "candidate":NEXT,"status":"manual_review_required","merge_authorized":False}

    def reserve(self):
        train.enqueue(self.q,self.project,1,HEAD,"P1",preflight_acknowledged=True,observer=self.observe)
        active=train.reserve(self.q,self.project,observer=self.observe)["ticket"]
        self.calls=[]
        return active

    def assess(self,active,assessor=None,observer=None):
        return train.assess_reserved(self.q,self.project,active["id"],active["revision"],
            assessor or self.report,observer=observer or self.observe)

    def evidence_count(self):
        return self.q.db.execute("SELECT count(*) FROM integration_evidence").fetchone()[0]

    def test_exact_result_is_private_durable_and_independent_work_can_progress(self):
        active=self.reserve()
        work_id,_=self.q.enqueue("example","correctness","independent","P1",
                                "Investigate an unrelated defect",{"kind":"demo"})
        worker=Queue(self.state)
        self.addCleanup(worker.close)
        def assessing(project,number):
            # A second real connection can claim ordinary work while the final
            # integration slot is reserved and its assessor is still running.
            self.assertEqual(worker.claim()["id"],work_id)
            return self.report(project,number)
        result=self.assess(active,assessor=assessing)
        self.assertEqual(self.calls,["observe","assess","observe"])
        self.assertEqual(result["integration_ticket"],{"id":active["id"],"revision":active["revision"]})
        self.assertIs(result["merge_authorized"],False)
        self.assertEqual(result["status"],"manual_review_required")
        self.assertEqual(train.ticket(self.q,self.project,active["id"]),active)
        self.assertGreater(result["integration_record_id"],0)
        self.q.close()
        reopened=Queue(self.state)
        self.addCleanup(reopened.close)
        row=reopened.db.execute("SELECT * FROM integration_evidence WHERE id=?",
                                (result["integration_record_id"],)).fetchone()
        self.assertEqual((row["ticket_id"],row["revision"]),(active["id"],active["revision"]))
        stored=json.loads(row["report"])
        for key in ("repository","pr","head","base","candidate","status","merge_authorized"):
            self.assertEqual(stored[key],result[key])
        self.assertGreater(row["created"],0)
        self.assertEqual(train.ticket(reopened,self.project,active["id"]),active)
        self.assertEqual(self.state.stat().st_mode&0o077,0)
        self.assertEqual((self.state/"queue.sqlite").stat().st_mode&0o077,0)

    def test_missing_queued_or_released_ticket_never_calls_assessor(self):
        with self.assertRaises(ValueError):
            train.assess_reserved(self.q,self.project,999,1,self.report,observer=self.observe)
        active=train.enqueue(self.q,self.project,1,HEAD,"P1",preflight_acknowledged=True,
                             observer=self.observe)["ticket"]
        self.calls=[]
        with self.assertRaises(ValueError):self.assess(active)
        released=train.release(self.q,self.project,active["id"],active["revision"],"withdrawn")["ticket"]
        with self.assertRaises(ValueError):self.assess(released)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.evidence_count(),0)

    def test_stale_revision_rejects_before_observation_or_assessment(self):
        active=self.reserve()
        with self.assertRaises(ValueError):self.assess(dict(active,revision=active["revision"]-1))
        self.assertEqual(self.calls,[])
        self.assertEqual(self.evidence_count(),0)

    def test_preassessment_drift_or_missing_exact_candidate_never_calls_assessor(self):
        active=self.reserve()
        original=dict(self.observed)
        changes=({"state":"CLOSED"},{"head":OTHER},{"base":OTHER},
                 {"reported_pr_base":OTHER},{"reported_candidate":None},{"reported_candidate":"short"})
        for change in changes:
            with self.subTest(change=change):
                self.observed=original|change;self.calls=[]
                with self.assertRaises(ValueError):self.assess(active)
                self.assertNotIn("assess",self.calls)
                self.assertEqual(self.evidence_count(),0)
        self.assertEqual(train.ticket(self.q,self.project,active["id"]),active)

    def test_head_base_candidate_or_open_state_change_during_assessment_is_not_recorded(self):
        active=self.reserve()
        original=dict(self.observed)
        for change in ({"head":OTHER},{"base":OTHER},{"reported_candidate":OTHER},
                       {"reported_pr_base":OTHER},{"state":"MERGED"}):
            with self.subTest(change=change):
                self.observed=dict(original);self.calls=[]
                def assessing(project,number):
                    result=self.report(project,number)
                    self.observed.update(change)
                    return result
                with self.assertRaises(ValueError):self.assess(active,assessor=assessing)
                self.assertEqual(self.calls,["observe","assess","observe"])
                self.assertEqual(self.evidence_count(),0)
        self.assertEqual(train.ticket(self.q,self.project,active["id"]),active)

    def test_concurrent_release_during_assessment_cannot_record_a_result(self):
        active=self.reserve()
        operator=Queue(self.state)
        self.addCleanup(operator.close)
        def assessing(project,number):
            train.release(operator,project,active["id"],active["revision"],"deferred")
            return self.report(project,number)
        with self.assertRaises(ValueError):self.assess(active,assessor=assessing)
        self.assertEqual(train.ticket(self.q,self.project,active["id"])["status"],"released")
        self.assertEqual(self.evidence_count(),0)

    def test_concurrent_revision_change_after_final_observation_cannot_record_result(self):
        active=self.reserve()
        operator=Queue(self.state)
        self.addCleanup(operator.close)
        observations=0
        def observing(project,number):
            nonlocal observations
            result=self.observe(project,number);observations+=1
            if observations==2:
                # Restore identical remote coordinates after two explicit
                # rebinds: only the durable revision detects this intervening work.
                changed=train.rebind(operator,project,active["id"],active["revision"],OTHER,BASE,
                    acknowledge_invalidated=True,observer=lambda *_:result|{"head":OTHER})["ticket"]
                train.rebind(operator,project,changed["id"],changed["revision"],HEAD,BASE,
                    acknowledge_invalidated=True,observer=lambda *_:result)
            return result
        with self.assertRaises(ValueError):self.assess(active,observer=observing)
        current=train.ticket(self.q,self.project,active["id"])
        self.assertEqual((current["head"],current["base"]),(HEAD,BASE))
        self.assertGreater(current["revision"],active["revision"])
        self.assertEqual(self.evidence_count(),0)

    def test_report_for_another_repository_pr_or_exact_candidate_is_rejected(self):
        active=self.reserve()
        changes=({"repository":"other/example"},{"pr":2},{"head":OTHER},
                 {"base":OTHER},{"candidate":OTHER})
        for change in changes:
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    self.assess(active,assessor=lambda p,n:self.report(p,n)|change)
                self.assertEqual(self.evidence_count(),0)

    def test_assessor_cannot_grant_merge_authority_or_invent_a_readiness_status(self):
        active=self.reserve()
        for change in ({"merge_authorized":True},{"merge_authorized":0},
                       {"merge_authorized":None},{"status":"approved"}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    self.assess(active,assessor=lambda p,n:self.report(p,n)|change)
                self.assertEqual(self.evidence_count(),0)

    def test_blocked_assessment_is_retained_without_changing_its_disposition(self):
        active=self.reserve()
        result=self.assess(active,assessor=lambda p,n:self.report(p,n)|{
            "status":"blocked","blockers":["Exact local validation is unavailable"]})
        self.assertEqual(result["status"],"blocked")
        self.assertEqual(result["blockers"],["Exact local validation is unavailable"])
        self.assertIs(result["merge_authorized"],False)
        self.assertEqual(self.evidence_count(),1)

    def test_assessor_failure_leaves_no_evidence_and_keeps_reservation(self):
        active=self.reserve()
        def unavailable(*_):raise RuntimeError("Evidence source unavailable")
        with self.assertRaises(RuntimeError):self.assess(active,assessor=unavailable)
        self.assertEqual(self.evidence_count(),0)
        self.assertEqual(train.ticket(self.q,self.project,active["id"]),active)

    def test_rebound_ticket_cannot_reuse_prior_revision_or_report(self):
        active=self.reserve()
        original_report=self.report(self.project,1)
        first=self.assess(active)
        self.observed["head"]=OTHER
        self.observed["reported_candidate"]=HEAD
        current=train.rebind(self.q,self.project,active["id"],active["revision"],OTHER,BASE,
            acknowledge_invalidated=True,observer=self.observe)["ticket"]
        self.calls=[]
        with self.assertRaises(ValueError):self.assess(active)
        self.assertEqual(self.calls,[])
        with self.assertRaises(ValueError):self.assess(current,assessor=lambda *_:dict(original_report))
        self.assertEqual(self.evidence_count(),1)
        fresh=self.assess(current,assessor=lambda *_:original_report|{"head":OTHER,"candidate":HEAD})
        self.assertEqual(fresh["integration_ticket"],{"id":current["id"],"revision":current["revision"]})
        self.assertNotEqual(first["integration_record_id"],fresh["integration_record_id"])
        self.assertEqual(self.evidence_count(),2)

    def test_record_bounds_and_historical_projection_do_not_certify_freshness(self):
        active=self.reserve()
        with self.assertRaises(ValueError):
            self.assess(active,assessor=lambda p,n:self.report(p,n)|{"details":"x"*256_001})
        self.assertEqual(self.evidence_count(),0)
        for _ in range(21):self.assess(active)
        train.release(self.q,self.project,active["id"],active["revision"],"deferred")
        history=train.evidence_history(self.q,self.project,active["id"])
        self.assertEqual(len(history["records"]),20)
        self.assertTrue(history["historical_only"])
        self.assertFalse(history["remote_state_checked"])
        self.assertFalse(history["merge_authorized"])
        self.assertEqual(history["ticket"]["status"],"released")
        self.assertEqual(history["records"][0]["revision"],active["revision"])

    def test_cli_requires_exact_slot_and_preserves_assessment_and_history(self):
        from kikiops.cli import main
        active=self.reserve();root=Path(self.temp.name)
        repo=root/"repo";repo.mkdir()
        config=root/"config.json"
        config.write_text(json.dumps({"state":str(self.state),"projects":[{
            "name":"example","path":str(repo),"repository":"example/example","roles":["reviewer"]}]}))
        config.chmod(0o600)
        for name in ("plan","policy"):
            path=root/(name+".json");path.write_text("{}");path.chmod(0o600)
        args=["--config",str(config),"merge-readiness","example","1","--plan",str(root/"plan.json"),
              "--policy",str(root/"policy.json")]
        with redirect_stderr(StringIO()),self.assertRaises(SystemExit) as missing:
            main(args)
        self.assertEqual(missing.exception.code,2)
        def remote(args):
            if args[:2]==["api","--hostname"]:return {"object":{"sha":BASE}}
            return {"number":1,"state":"OPEN","headRefOid":HEAD,"baseRefOid":BASE,
                    "baseRefName":"main","isDraft":False,"statusCheckRollup":[],
                    "potentialMergeCommit":{"oid":NEXT}}
        opts=["--ticket",str(active["id"]),"--revision",str(active["revision"])]
        def run(arguments,expected):
            out,err=StringIO(),StringIO()
            with redirect_stdout(out),redirect_stderr(err):code=main(arguments)
            self.assertEqual(code,expected,err.getvalue())
            return json.loads(out.getvalue()) if out.getvalue() else None
        with patch("kikiops.issues.gh_json",side_effect=remote),patch("kikiops.review_evidence.gh_json",side_effect=remote), \
                patch("kikiops.cli.assess_merge_readiness",return_value=self.report(self.project,1)) as assessor:
            report=run(args+opts,0)
            self.assertEqual(assessor.call_count,1)
            self.assertEqual(report["integration_ticket"]["id"],active["id"])
            stale=opts.copy();stale[-1]=str(active["revision"]-1)
            run(args+stale,1)
            self.assertEqual(assessor.call_count,1)
            history=run(["--config",str(config),"merge-train","example","evidence",str(active["id"])],0)
            self.assertTrue(history["historical_only"])
            self.assertEqual(history["records"][0]["id"],report["integration_record_id"])

if __name__=="__main__":unittest.main()
