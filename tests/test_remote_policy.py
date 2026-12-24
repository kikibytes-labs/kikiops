"""Remote rule/check evidence using only mocked GET responses, no live workflows."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch
from kikiops.config import Project, ROLES
from kikiops.github import IntakeError
from kikiops.remote_policy import inspect, api_get, assess_requirements, observed_policy, exact_check_data, parse_classic

BASE="a"*40;HEAD="b"*40;MERGE="c"*40;NEW="d"*40


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.project=Project("sample",Path("/fixture/repo"),"example/example","main",ROLES)
        self.pr={"number":2,"state":"OPEN","headRefOid":HEAD,"baseRefOid":BASE,"baseRefName":"main",
                 "isDraft":False,"potentialMergeCommit":{"oid":MERGE},"statusCheckRollup":[]}
        self.branch={"name":"main","sha":BASE,"protected":True}
        self.rules=[{"type":"required_status_checks","parameters":{
            "strict_required_status_checks_policy":True,"required_status_checks":[{"context":"test","integration_id":9}]}}]
        self.classic={"strict":True,"contexts":["lint"],"checks":[{"context":"lint","app_id":None}]}
        self.commit={"sha":MERGE,"parents":[BASE,HEAD]}
        self.runs={"total_count":2,"check_runs":[
            {"name":"test","head_sha":MERGE,"status":"completed","conclusion":"success","app_id":9,"id":1},
            {"name":"lint","head_sha":MERGE,"status":"completed","conclusion":"success","app_id":5,"id":2}]}
        self.statuses={"sha":MERGE,"total_count":0,"statuses":[]}
        self.paths=[]
        self.handlers={}

    def read(self,project,suffix,jq):
        self.assertEqual(project.repository,"example/example")
        self.paths.append(suffix)
        if suffix in self.handlers:return self.handlers[suffix]()
        if suffix=="branches/main":return deepcopy(self.branch)
        if suffix=="rules/branches/main?per_page=100":return deepcopy(self.rules)
        if suffix=="branches/main/protection/required_status_checks":return deepcopy(self.classic)
        if suffix==f"git/commits/{MERGE}":return deepcopy(self.commit)
        if suffix==f"commits/{MERGE}/check-runs?filter=latest&per_page=100":return deepcopy(self.runs)
        if suffix==f"commits/{MERGE}/status?per_page=100":return deepcopy(self.statuses)
        self.fail("Unexpected API path: "+suffix)

    def inspect(self,**kwargs):
        opts={"reader":self.read,"pr_reader":lambda p,n:deepcopy(self.pr)}
        opts.update(kwargs)
        return inspect(self.project,2,**opts)

    def test_verified_candidate_named_requirements_no_merge_permission(self):
        result=self.inspect()
        self.assertEqual(result["candidate"],MERGE)
        self.assertTrue(result["test_merge_parents_verified"])
        self.assertEqual(result["named_status_check_evidence"],"observed_named_checks_passed")
        self.assertFalse(result["merge_authorized"])
        self.assertEqual({c["context"]:c["status"] for c in result["checks"]},{"lint":"passed","test":"passed"})
        self.assertEqual(len(self.paths),11)

    def test_classic_access_denial_never_assumes_no_checks(self):
        self.handlers["branches/main/protection/required_status_checks"]=lambda:(_ for _ in ()).throw(IntakeError("not available"))
        result=self.inspect()
        self.assertEqual(result["status"],"policy_incomplete")
        self.assertEqual(result["named_status_check_evidence"],"unknown")
        self.assertFalse(result["merge_authorized"])

    def test_missing_rules_or_extra_validation_rules_block_claim(self):
        self.rules.append({"type":"workflows","parameters":None})
        self.assertEqual(self.inspect()["status"],"policy_incomplete")
        self.handlers["rules/branches/main?per_page=100"]=lambda:None
        self.assertEqual(self.inspect()["status"],"policy_incomplete")

    def test_unprotected_empty_rules_reports_only_no_requirements_observed(self):
        self.branch["protected"]=False;self.rules=[]
        result=self.inspect()
        self.assertEqual(result["named_status_check_evidence"],"no_requirements_observed")
        self.assertFalse(result["merge_authorized"])
        self.assertNotIn("branches/main/protection/required_status_checks",self.paths)
        self.assertFalse(any("check-runs" in p for p in self.paths))

    def test_pinned_app_wrong_source_and_ambiguous_status(self):
        self.runs["check_runs"][0]["app_id"]=8
        result=self.inspect()
        self.assertEqual(next(c for c in result["checks"] if c["context"]=="test")["status"],"source_unverified")
        self.runs["check_runs"][0]["app_id"]=9
        self.statuses.update(total_count=1,statuses=[{"context":"test","state":"success","id":10}])
        result=self.inspect()
        self.assertEqual(next(c for c in result["checks"] if c["context"]=="test")["status"],"source_unverified")

    def test_duplicate_context_check_and_status_both_must_pass(self):
        self.statuses.update(total_count=1,statuses=[{"context":"lint","state":"pending","id":11}])
        result=self.inspect()
        self.assertEqual(next(c for c in result["checks"] if c["context"]=="lint")["status"],"non_passing")
        self.assertEqual(result["named_status_check_evidence"],"non_passing_or_unverified")

    def test_cancelled_skipped_neutral_pending_not_green(self):
        for conclusion in ("cancelled","skipped","neutral","failure"):
            self.runs["check_runs"][1]["conclusion"]=conclusion
            result=self.inspect()
            self.assertEqual(next(c for c in result["checks"] if c["context"]=="lint")["status"],"non_passing")

    def test_missing_merge_candidate_no_head_fallback(self):
        self.pr["potentialMergeCommit"]=None
        result=self.inspect()
        self.assertEqual(result["status"],"merge_candidate_unavailable")
        self.assertFalse(any("check-runs" in p for p in self.paths))
        self.pr["potentialMergeCommit"]={"oid":MERGE}
        self.commit["parents"]=[NEW,HEAD]
        self.assertEqual(self.inspect()["status"],"merge_candidate_parents_unverified")

    def test_changed_requirements_candidate_or_check_is_stale(self):
        changes=iter([deepcopy(self.rules),[]])
        self.handlers["rules/branches/main?per_page=100"]=lambda:next(changes)
        self.assertEqual(self.inspect()["status"],"stale")
        self.handlers={}
        states=iter([self.pr,{**self.pr,"potentialMergeCommit":{"oid":NEW}}])
        self.assertEqual(self.inspect(pr_reader=lambda p,n:next(states))["status"],"stale")
        changed=deepcopy(self.runs);changed["check_runs"][0]["conclusion"]="cancelled"
        replies=iter([self.runs,changed])
        self.handlers[f"commits/{MERGE}/check-runs?filter=latest&per_page=100"]=lambda:next(replies)
        self.assertEqual(self.inspect()["status"],"stale")

    def test_invalid_sha_or_incomplete_response_is_unknown(self):
        self.runs["check_runs"][0]["head_sha"]=HEAD
        self.assertEqual(self.inspect()["status"],"check_data_unavailable")
        self.runs["check_runs"][0]["head_sha"]=MERGE
        self.runs["total_count"]=101
        self.assertEqual(self.inspect()["status"],"check_data_unavailable")

    def test_quota_stops_remaining_reads(self):
        self.handlers["rules/branches/main?per_page=100"]=lambda:(_ for _ in ()).throw(IntakeError("quota",quota=True))
        with self.assertRaises(IntakeError):self.inspect()
        self.assertEqual(self.paths,["branches/main","rules/branches/main?per_page=100"])

    def test_contexts_without_app_metadata_are_incomplete(self):
        with self.assertRaises(ValueError):parse_classic({"strict":True,"contexts":["test"]})
        with self.assertRaises(ValueError):parse_classic({"strict":True,"contexts":["test"],"checks":[]})

    def test_api_request_is_explicit_get_and_bounded_metadata(self):
        with patch("kikiops.remote_policy.gh_json",return_value={}) as gh:
            api_get(self.project,"branches/main","{name,protected,sha:.commit.sha}")
        args=gh.call_args.args[0]
        self.assertEqual(args[:6],["api","--hostname","github.com","--method","GET","repos/example/example/branches/main"])
        self.assertIn("--jq",args)
        self.assertNotIn("POST",args)


if __name__=="__main__":unittest.main()
