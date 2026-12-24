"""Offline read-only evidence tests. No GitHub, container, model, or CI calls."""
from copy import deepcopy
from pathlib import Path
import unittest
from kikiops.config import Project, ROLES
from kikiops.local_validation import digest
from kikiops.merge_readiness import assess, private_policy

BASE="a"*40
HEAD="b"*40
MERGE="c"*40
OTHER="d"*40


class MergeReadinessTest(unittest.TestCase):
    def setUp(self):
        self.project=Project("sample",Path("/fixture/repo"),"example/example","main",ROLES)
        self.plan={"schema":1,"enabled":True,"isolated_host_acknowledged":True,"project":"sample",
                   "docker_socket":"/var/run/docker.sock","image_id":"sha256:"+"1"*64,
                   "environment_epoch":"fixture","cache_hours":24,"max_snapshot_mb":16,
                   "resources":{"cpus":1,"memory_mb":1024,"workspace_mb":512,"pids":128},
                   "full_paths":[],"checks":[{"name":"core","argv":["/bin/true"],"timeout_seconds":5,"paths":[]}]}
        self.policy={"schema":1,"repository":"example/example","repository_id":100,"base":"main",
                     "author_ids":[101],"reviewer_ids":[102]}
        self.pr={"number":12,"state":"OPEN","headRefOid":HEAD,"baseRefName":"main","baseRefOid":BASE,
                 "isDraft":False,"mergeable":"MERGEABLE","reviewDecision":"APPROVED","mergeStateStatus":"CLEAN",
                 "statusCheckRollup":[],"potentialMergeCommit":{"oid":MERGE}}
        self.repo={"id":100,"full_name":"example/example","allow_merge_commit":True}
        self.meta={"number":12,"state":"open","draft":False,"mergeable":True,"author_id":101,
                   "head":HEAD,"base":BASE,"base_ref":"main","head_repo_id":100,"base_repo_id":100}
        self.reviews=[{"id":1,"user_id":102,"state":"APPROVED","commit_id":HEAD}]
        self.calls=[]
        self.local_changes={}
        self.remote_changes={}

    def reader(self,project,suffix,jq):
        self.assertEqual(project,self.project)
        self.calls.append(suffix)
        return deepcopy({"":self.repo,"pulls/12":self.meta,
                         "pulls/12/reviews?per_page=100":self.reviews}[suffix])

    def local(self,project,state,plan,candidate,base,**kwargs):
        self.calls.append("local")
        self.assertEqual((candidate,base),(MERGE,BASE))
        self.assertEqual(kwargs,{"evidence_only":True,"execute":False,"targeted":False})
        return {"project":"sample","candidate":MERGE,"base":BASE,"plan_digest":digest(plan),
                "environment_digest":"2"*64,"mode":"full","status":"full_passed",
                "includes_supplied_base":True,"evidence_only":True,"merge_authorized":False,
                "github_checks_verified":False,
                "checks":[{"name":"core","status":"passed","cached":True,"receipt":"3"*64,
                           "finished_at":99}]} | self.local_changes

    def remote(self,project,number,**kwargs):
        self.calls.append("remote")
        self.assertEqual(kwargs["candidate_kind"],"merge")
        return {"repository":"example/example","pr":12,"head":HEAD,"base":BASE,"candidate":MERGE,
                "candidate_kind":"merge","status":"review_only","test_merge_parents_verified":True,
                "merge_authorized":False,"named_status_check_evidence":"observed_named_checks_passed"} | self.remote_changes

    def run_gate(self,**kwargs):
        opts={"reader":self.reader,"pr_reader":lambda *_:deepcopy(self.pr),
              "remote_reader":self.remote,"evidence_reader":self.local,"now":lambda:100}
        opts.update(kwargs)
        return assess(self.project,Path("/fixture/state"),self.plan,self.policy,12,**opts)

    def test_exact_candidate_approval_only_manual_review(self):
        report=self.run_gate()
        self.assertEqual(report["status"],"manual_review_required")
        self.assertFalse(report["merge_authorized"])
        self.assertEqual(report["github_account_approvals"],[{"review_id":1,"account_id":102,"head":HEAD}])
        self.assertEqual(report["candidate"],MERGE)
        self.assertTrue(report["evidence_digest"])
        self.assertEqual(self.calls,["local","","pulls/12","pulls/12/reviews?per_page=100",
                                    "remote","","pulls/12","pulls/12/reviews?per_page=100"])

    def test_author_and_reviewer_allowlists_disjoint(self):
        self.policy["reviewer_ids"]=[101]
        with self.assertRaises(ValueError):self.run_gate()
        self.assertEqual(self.calls,[])

    def test_wrong_identity_fork_and_method(self):
        for target,key,value in [(self.meta,"author_id",999),(self.meta,"head_repo_id",999),
                                 (self.repo,"id",999),(self.repo,"allow_merge_commit",False),
                                 (self.meta,"head",OTHER)]:
            with self.subTest(key=key):
                old=target[key];target[key]=value
                self.assertEqual(self.run_gate()["status"],"blocked")
                target[key]=old

    def test_old_dismissed_and_untrusted_review(self):
        for changes in ({"commit_id":OTHER},{"state":"DISMISSED"},{"user_id":999},{"user_id":101}):
            with self.subTest(changes=changes):
                self.reviews=[{"id":1,"user_id":102,"state":"APPROVED","commit_id":HEAD}|changes]
                self.assertEqual(self.run_gate()["status"],"blocked")

    def test_substantive_later_decision_and_comment(self):
        self.reviews.append({"id":2,"user_id":102,"state":"COMMENTED","commit_id":HEAD})
        self.assertEqual(self.run_gate()["status"],"manual_review_required")
        self.reviews.append({"id":3,"user_id":103,"state":"CHANGES_REQUESTED","commit_id":OTHER})
        self.assertEqual(self.run_gate()["status"],"blocked")
        self.reviews[-1]["state"]="DISMISSED"
        self.assertEqual(self.run_gate()["status"],"manual_review_required")
        self.reviews.append({"id":4,"user_id":102,"state":"DISMISSED","commit_id":HEAD})
        self.assertEqual(self.run_gate()["status"],"blocked")

    def test_full_page_and_missing_user_fail_closed(self):
        self.reviews=[dict(self.reviews[0],id=i+1) for i in range(100)]
        with self.assertRaises(ValueError):self.run_gate()
        self.reviews=[dict(self.reviews[0],user_id=None)]
        with self.assertRaises(ValueError):self.run_gate()

    def test_only_current_exact_full_candidate_local_evidence(self):
        for change in ({"candidate":HEAD},{"status":"targeted_passed","mode":"targeted"},
                       {"includes_supplied_base":False},{"environment_digest":"unknown"},
                       {"evidence_only":False},{"checks":[]},{"status":"incomplete"}):
            with self.subTest(change=change):
                self.calls=[];self.local_changes=change
                self.assertEqual(self.run_gate()["status"],"blocked")
                self.assertEqual(self.calls,["local"])

    def test_remote_unknown_or_wrong_candidate(self):
        for change in ({"candidate":HEAD},{"base":OTHER},{"test_merge_parents_verified":False},
                       {"status":"policy_incomplete"},{"named_status_check_evidence":"non_passing_or_unverified"}):
            self.remote_changes=change
            self.assertEqual(self.run_gate()["status"],"blocked")

    def test_pr_or_review_changes_during_inspection(self):
        def remote(*args,**kwargs):
            self.reviews[0]["state"]="DISMISSED"
            return self.remote(*args,**kwargs)
        self.assertEqual(self.run_gate(remote_reader=remote)["status"],"blocked")
        self.reviews[0]["state"]="APPROVED"
        def changed(*args,**kwargs):
            self.pr["baseRefOid"]=OTHER
            return self.remote(*args,**kwargs)
        self.assertEqual(self.run_gate(remote_reader=changed)["status"],"blocked")

    def test_draft_or_unclean_gate_no_further_reads(self):
        self.pr["isDraft"]=True
        self.assertEqual(self.run_gate()["status"],"blocked")
        self.assertEqual(self.calls,[])

    def test_receipt_expires_during_reads(self):
        times=iter([100,100_000])
        self.assertEqual(self.run_gate(now=lambda:next(times))["status"],"blocked")

    def test_nonpassing_rollup_blocks_before_local_proof(self):
        self.pr["statusCheckRollup"]=[{"status":"COMPLETED","conclusion":"FAILURE"}]
        self.assertEqual(self.run_gate()["status"],"blocked")
        self.assertEqual(self.calls,[])
