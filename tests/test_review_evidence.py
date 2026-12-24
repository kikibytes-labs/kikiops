"""Read-only PR evidence handoff: external reads and validation lookup are mocked."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch
from kikiops.config import Project, ROLES
from kikiops.local_validation import digest, validate_plan
from kikiops.review_evidence import assess, read_pr, check_status

BASE="a"*40;HEAD="b"*40;NEW="c"*40


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.project=Project("sample",Path("/fixture/repo"),"example/example","main",ROLES)
        self.plan={"schema":1,"enabled":True,"isolated_host_acknowledged":True,"project":"sample",
                   "docker_socket":"/var/run/docker.sock","image_id":"sha256:"+"1"*64,
                   "environment_epoch":"fixture","cache_hours":24,"max_snapshot_mb":16,
                   "resources":{"cpus":1,"memory_mb":1024,"workspace_mb":512,"pids":128},
                   "full_paths":[],"checks":[{"name":"core","argv":["/bin/true"],"timeout_seconds":5,"paths":[]}]}
        self.pr={"number":12,"state":"OPEN","headRefOid":HEAD,"baseRefName":"main","baseRefOid":BASE,
                 "isDraft":False,"mergeable":"MERGEABLE","reviewDecision":"APPROVED","mergeStateStatus":"CLEAN",
                 "statusCheckRollup":[]}
        self.calls=[]

    def evidence(self,*args,**kwargs):
        self.calls.append((args,kwargs))
        self.assertEqual(args[3:],(HEAD,BASE))
        self.assertEqual(kwargs,{"evidence_only":True,"execute":False,"targeted":False})
        return {"status":"full_passed","mode":"full","project":"sample","candidate":HEAD,"base":BASE,
                "evidence_only":True,"includes_supplied_base":True,
                "plan_digest":digest(validate_plan(self.plan,self.project)),
                "checks":[{"name":"core","status":"passed","cached":True}]}

    def assess(self,**kwargs):
        opts={"reader":lambda *a:deepcopy(self.pr),"base_reader":lambda p:BASE,"evidence_reader":self.evidence}
        opts.update(kwargs)
        return assess(self.project,Path("/fixture/state"),self.plan,12,**opts)

    def test_full_local_pass_is_only_review_evidence(self):
        report=self.assess()
        self.assertTrue(report["local_evidence_current"])
        self.assertTrue(report["head_includes_current_base"])
        self.assertFalse(report["merge_authorized"])
        self.assertEqual(report["required_remote_checks"],"not_verified")
        self.assertEqual(report["verdict"],"review_only")
        self.assertEqual(len(self.calls),1)

    def test_initial_stale_base_skips_lookup(self):
        report=self.assess(base_reader=lambda p:NEW)
        self.assertEqual(report["verdict"],"stale")
        self.assertEqual(self.calls,[])

    def test_changed_pr_or_base_invalidates_evidence(self):
        for updated in ({**self.pr,"headRefOid":NEW},{**self.pr,"isDraft":True},
                        {**self.pr,"statusCheckRollup":[{"status":"IN_PROGRESS"}]}):
            values=iter([self.pr,updated])
            report=self.assess(reader=lambda *a:next(values))
            self.assertEqual(report["verdict"],"stale")
            self.assertEqual(report["local_validation"]["status"],"stale")
            self.assertFalse(report["local_evidence_current"])
        bases=iter([BASE,NEW])
        report=self.assess(base_reader=lambda p:next(bases))
        self.assertEqual(report["verdict"],"stale")

    def test_wrong_target_or_closed_skips_local_validation(self):
        for changed in ({**self.pr,"state":"CLOSED"},{**self.pr,"baseRefName":"release"}):
            report=self.assess(reader=lambda *a:changed,base_reader=lambda *a:self.fail("read wrong target"))
            self.assertEqual(report["verdict"],"not_eligible")
        self.assertEqual(self.calls,[])

    def test_targeted_or_wrong_plan_never_current_full(self):
        for patch_values in ({"status":"targeted_passed","mode":"targeted"},{"base":NEW},
                             {"plan_digest":"mismatch"},{"checks":[]},{"evidence_only":False}):
            def read(*args,**kwargs):return {**self.evidence(*args,**kwargs),**patch_values}
            self.assertFalse(self.assess(evidence_reader=read)["local_evidence_current"])

    def test_head_must_contain_actual_current_base(self):
        report=self.assess(evidence_reader=lambda *a,**k:{**self.evidence(*a,**k),"includes_supplied_base":False})
        self.assertTrue(report["local_evidence_current"])
        self.assertFalse(report["head_includes_current_base"])
        self.assertFalse(report["merge_authorized"])

    def test_ambiguous_rollup_never_claims_required_green(self):
        self.pr["statusCheckRollup"]=[{"status":"COMPLETED","conclusion":"SKIPPED"},
                                      {"state":"PENDING"},{"status":"COMPLETED","conclusion":"CANCELLED"},
                                      {"status":"COMPLETED","conclusion":"SUCCESS"}]
        report=self.assess()
        self.assertEqual(report["reported_check_counts"],{"skipped":1,"pending":1,"cancelled":1,"passed":1})
        self.assertEqual(report["required_remote_checks"],"not_verified")
        self.pr["statusCheckRollup"]=None
        report=self.assess()
        self.assertFalse(report["reported_check_rollup_available"])
        self.assertFalse(report["merge_authorized"])

    def test_unavailable_container_does_not_fake_green(self):
        def unavailable(*a,**k):raise ValueError("private fixture")
        report=self.assess(evidence_reader=unavailable)
        self.assertEqual(report["local_validation"],{"status":"unavailable","reason":"ValueError"})
        self.assertFalse(report["local_evidence_current"])

    def test_read_pr_only_reads_allowlisted_metadata(self):
        with patch("kikiops.review_evidence.gh_json",return_value=self.pr) as read:
            self.assertEqual(read_pr(self.project,12)["headRefOid"],HEAD)
            args=read.call_args.args[0]
            self.assertEqual(args[:5],["pr","view","12","--repo","github.com/example/example"])
            self.assertNotIn("body",args[-1].split(","))
        self.assertEqual(check_status({"state":"ERROR"}),"failed")
        self.assertEqual(check_status({"status":"QUEUED"}),"pending")


if __name__=="__main__":unittest.main()
