"""No actual container engine, remote repo, AI call or GitHub workflow."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from kikiops.config import Project, ROLES
from kikiops.local_executor import LocalDocker
from kikiops.local_validation import run_local, validate_plan, select_checks, private_plan_file
from kikiops.validation_snapshot import materialize


class FakeExecutor:
    def __init__(self, calls, fingerprint="fixture", statuses=None):
        self.calls=calls
        self.identity=fingerprint
        self.statuses=statuses or {}

    def fingerprint(self):
        return {"image":"fixture","engine":self.identity}

    def run(self, source, check, *, name):
        assert (source/"core.py").read_text()=="value = 1\n"
        assert (source/".gitattributes").exists()
        assert (source/"included.txt").read_text()=="committed fixture\n"
        self.calls.append(check["name"])
        status=self.statuses.get(check["name"],"passed")
        return {"status":status,"exit_code":0 if status=="passed" else 1,"output_tail":"fixture","detail":"mocked local result","cleanup_confirmed":True}


class LocalValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        self.state=self.root/"state"
        self.git("init","-q","-b","main")
        (self.repo/"core.py").write_text("value = 1\n")
        (self.repo/".gitattributes").write_text("included.txt export-ignore\n")
        (self.repo/"included.txt").write_text("committed fixture\n")
        (self.repo/"docs").mkdir()
        (self.repo/"docs"/"readme.md").write_text("old\n")
        (self.repo/"app").mkdir()
        (self.repo/"app"/"a.py").write_text("old\n")
        (self.repo/"run.sh").write_text("#!/bin/sh\n")
        (self.repo/"run.sh").chmod(0o755)
        self.git("add",".");self.commit("base")
        self.base=self.git("rev-parse","HEAD").decode().strip()
        (self.repo/"docs"/"readme.md").write_text("new\n")
        self.git("add",".");self.commit("docs")
        self.head=self.git("rev-parse","HEAD").decode().strip()
        self.project=Project("sample",self.repo,"example/example","main",ROLES)
        self.plan={"schema":1,"enabled":True,"isolated_host_acknowledged":True,"project":"sample",
                   "docker_socket":"/var/run/docker.sock","image_id":"sha256:"+"1"*64,
                   "environment_epoch":"fixture","cache_hours":24,"max_snapshot_mb":32,
                   "resources":{"cpus":2,"memory_mb":2048,"pids":128,"workspace_mb":512},
                   "full_paths":["core.py"],"checks":[
                       {"name":"core","argv":["/usr/bin/test","-f","core.py"],"timeout_seconds":10,"paths":[]},
                       {"name":"docs","argv":["/usr/bin/test","-f","docs/readme.md"],"timeout_seconds":10,"paths":["docs/"]},
                       {"name":"app","argv":["/usr/bin/test","-f","app/a.py"],"timeout_seconds":10,"paths":["app/"]}]}
        self.calls=[]
        self.fake=FakeExecutor(self.calls)

    def tearDown(self):self.tmp.cleanup()

    def git(self,*args):
        return subprocess.run(["git","-C",str(self.repo),*args],capture_output=True,check=True).stdout

    def commit(self,message):
        self.git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm",message)

    def new_commit(self):
        self.git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","--allow-empty","-qm","other")
        return self.git("rev-parse","HEAD").decode().strip()

    def run_plan(self,**kwargs):
        opts={"candidate":self.head,"base":self.base,"execute":True,"executor_factory":lambda *a:self.fake,"now":lambda:1000}
        opts.update(kwargs)
        plan=opts.pop("plan",self.plan)
        return run_local(self.project,self.state,plan,**opts)

    def test_preview_disabled_never_executes_or_creates_state(self):
        report=self.run_plan(plan={**self.plan,"enabled":False},execute=False,targeted=True,
                             executor_factory=lambda *a:self.fail("unexpected executor"))
        self.assertEqual(report["status"],"planned")
        self.assertEqual(report["mode"],"targeted")
        self.assertFalse(self.state.exists())

    def test_execute_requires_opt_in(self):
        with self.assertRaises(ValueError):
            self.run_plan(plan={**self.plan,"isolated_host_acknowledged":False},executor_factory=lambda *a:self.fail("unexpected executor"))

    def test_full_exact_snapshot_and_no_managed_checkout_mutation(self):
        (self.repo/"core.py").write_text("dirty local work\n")
        original=self.git("status","--porcelain")
        report=self.run_plan()
        self.assertEqual(report["status"],"full_passed")
        self.assertEqual(self.calls,["core","docs","app"])
        self.assertEqual(self.git("status","--porcelain"),original)
        self.assertFalse(report["merge_authorized"])
        self.assertFalse(report["github_checks_verified"])
        self.assertEqual(list((self.state/"validation").glob("validation-*/")),[])

    def test_cache_does_not_reexecute_unchanged_evidence(self):
        self.run_plan()
        report=self.run_plan()
        self.assertTrue(all(c["cached"] for c in report["checks"]))
        self.assertEqual(self.calls,["core","docs","app"])
        receipts=list((self.state/"validation").glob("*.json"))
        self.assertEqual(len(receipts),3)
        self.assertTrue(all(p.stat().st_mode&0o077==0 for p in receipts))

    def test_new_candidate_or_base_or_environment_invalidates(self):
        self.run_plan()
        head=self.new_commit()
        self.run_plan(candidate=head)
        self.run_plan(candidate=head,base=self.head)
        self.fake.identity="new-engine"
        self.run_plan(candidate=head,base=self.head)
        self.assertEqual(len(self.calls),12)

    def test_changed_plan_and_cache_expiry(self):
        self.run_plan()
        self.run_plan(plan={**self.plan,"environment_epoch":"changed"})
        self.run_plan(now=lambda:1000+25*3600)
        self.assertEqual(len(self.calls),9)

    def test_targeted_then_full_reuses_same_exact_checks(self):
        targeted=self.run_plan(targeted=True)
        self.assertEqual(targeted["status"],"targeted_passed")
        self.assertEqual(self.calls,["core","docs"])
        full=self.run_plan()
        self.assertEqual(full["status"],"full_passed")
        self.assertEqual(self.calls,["core","docs","app"])
        self.assertTrue(full["checks"][0]["cached"])
        self.assertFalse(full["checks"][2]["cached"])

    def test_unmapped_or_shared_or_config_paths_force_full(self):
        plan=validate_plan(self.plan,self.project)
        for path in ("unknown.txt","core.py","docs/config.yaml","package-lock.json"):
            selected,mode=select_checks(plan,[path],targeted=True,includes_base=True)
            self.assertEqual(mode,"full",path)
            self.assertEqual(len(selected),3)

    def test_nonancestor_base_is_not_merge_candidate(self):
        self.git("checkout","-q","--detach",self.base)
        other=self.new_commit()
        report=self.run_plan(base=other,targeted=True)
        self.assertFalse(report["includes_supplied_base"])
        self.assertEqual(report["mode"],"full")

    def test_failed_never_reused_as_pass_or_retried_silently(self):
        self.fake.statuses={"docs":"failed"}
        report=self.run_plan()
        self.assertEqual(report["status"],"incomplete")
        self.assertEqual(report["checks"][1]["status"],"failed")
        report=self.run_plan()
        self.assertEqual(report["status"],"incomplete")
        self.assertEqual(self.calls,["core","docs","app"])
        self.fake.statuses={}
        report=self.run_plan(retry_failed=True)
        self.assertEqual(report["status"],"full_passed")
        self.assertEqual(self.calls,["core","docs","app","docs"])

    def test_blocked_executor_does_not_start_following_checks(self):
        self.fake.statuses={"core":"blocked"}
        r=self.run_plan()
        self.assertEqual(r["status"],"incomplete")
        self.assertEqual(self.calls,["core"])
        self.assertEqual(r["checks"][1]["status"],"not_run")
        self.run_plan()
        self.assertEqual(self.calls,["core"])

    def test_evidence_only_never_starts_check(self):
        missing=self.run_plan(execute=False,evidence_only=True)
        self.assertEqual(missing["status"],"incomplete")
        self.assertEqual(self.calls,[])
        self.run_plan()
        cached=self.run_plan(execute=False,evidence_only=True)
        self.assertEqual(cached["status"],"full_passed")
        self.assertTrue(cached["evidence_only"])
        self.assertEqual(len(self.calls),3)

    def test_unconfirmed_cleanup_blocks_all_candidates_until_reconciled(self):
        class Uncertain(FakeExecutor):
            def run(self,source,check,*,name):
                return {"status":"blocked","exit_code":None,"cleanup_confirmed":False}
        self.fake=Uncertain(self.calls)
        report=self.run_plan()
        self.assertEqual(report["status"],"incomplete")
        active=self.state/"validation"/"active.json"
        self.assertTrue(active.is_file())
        self.fake=FakeExecutor(self.calls)
        with self.assertRaises(ValueError):
            self.run_plan(candidate=self.new_commit(),retry_failed=True)
        self.assertEqual(self.calls,[])

    def test_exact_tree_ignores_export_filters_and_dirty_work(self):
        (self.repo/"included.txt").write_text("dirty\n")
        out=self.root/"snapshot"
        n,total=materialize(self.project,self.head,out,max_bytes=100_000)
        self.assertEqual((out/"included.txt").read_text(),"committed fixture\n")
        self.assertTrue((out/"run.sh").stat().st_mode&0o100)
        self.assertGreater(n,3);self.assertGreater(total,0)
        with self.assertRaises(ValueError):
            materialize(self.project,self.head,self.root/"small",max_bytes=1)

    def test_symlink_never_materialized(self):
        (self.repo/"link").symlink_to("core.py")
        self.git("add",".");self.commit("link")
        head=self.git("rev-parse","HEAD").decode().strip()
        with self.assertRaises(ValueError):
            materialize(self.project,head,self.root/"snapshot",max_bytes=100_000)

    def test_storage_preflight_accounts_for_stream_and_extracted_tree(self):
        from kikiops import validation_snapshot as snapshots
        from kikiops.host_security import STORAGE_RESERVE_BYTES
        out=self.root/"snapshot"
        original=snapshots.git_read
        calls=[]
        def read(project,args,**kwargs):
            calls.append(args)
            return original(project,args,**kwargs)
        # Enough for all tiny file contents alone, but not allocation overhead
        # plus the simultaneous blob stream and free-space reserve.
        with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=STORAGE_RESERVE_BYTES+1000)),patch.object(snapshots,"git_read",side_effect=read):
            with self.assertRaisesRegex(ValueError,"storage"):
                materialize(self.project,self.head,out,max_bytes=100_000)
        self.assertNotIn(["cat-file","--batch"],calls)
        self.assertFalse(out.exists())
        with patch("kikiops.host_security.shutil.disk_usage",side_effect=OSError("private fixture detail")):
            with self.assertRaisesRegex(ValueError,"storage") as error:
                materialize(self.project,self.head,out,max_bytes=100_000)
        self.assertNotIn("private fixture detail",str(error.exception))
        self.assertFalse(out.exists())

    def test_snapshot_limits_accept_exact_boundary_and_reject_one_more(self):
        out=self.root/"counted"
        count,total=materialize(self.project,self.head,out,max_bytes=100_000)
        self.assertEqual(materialize(self.project,self.head,self.root/"exact",max_bytes=total,max_files=count),(count,total))
        for limits in ({"max_bytes":total-1,"max_files":count},{"max_bytes":total,"max_files":count-1}):
            with self.assertRaisesRegex(ValueError,"Snapshot"):
                materialize(self.project,self.head,self.root/"refused",**limits)
            self.assertFalse((self.root/"refused").exists())

    def test_storage_budget_counts_duplicate_blob_paths_and_both_disk_copies(self):
        from kikiops.host_security import STORAGE_RESERVE_BYTES
        data=b"x"*(1024*1024)
        (self.repo/"one.bin").write_bytes(data);(self.repo/"two.bin").write_bytes(data)
        self.git("add",".");self.commit("duplicate blob fixture")
        head=self.git("rev-parse","HEAD").decode().strip()
        # Three MiB fits the extracted two MiB and overhead, but cannot also
        # hold the batch stream. Deduplicating by blob ID is wrong for disk use.
        with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=STORAGE_RESERVE_BYTES+3*1024*1024)):
            with self.assertRaisesRegex(ValueError,"storage"):
                materialize(self.project,head,self.root/"refused",max_bytes=4*1024*1024)
        self.assertFalse((self.root/"refused").exists())

    def test_case_colliding_directory_names_block_snapshot(self):
        # This fixture requires a case-sensitive filesystem. On a case-insensitive
        # checkout Git can't create both paths in the same worktree.
        a=self.repo/"Alpha";b=self.repo/"alpha";a.mkdir()
        if b.exists():self.skipTest("case-insensitive host filesystem")
        b.mkdir();(a/"a").write_text("a");(b/"b").write_text("b")
        self.git("add",".");self.commit("case collision")
        head=self.git("rev-parse","HEAD").decode().strip()
        with self.assertRaises(ValueError):
            materialize(self.project,head,self.root/"snapshot",max_bytes=100_000)

    def test_plan_validates_private_scope_and_immutable_image(self):
        config=self.root/"plan.json";config.write_text(json.dumps(self.plan));config.chmod(0o600)
        self.assertEqual(private_plan_file(config,self.project,self.state),self.plan)
        config.chmod(0o644)
        with self.assertRaises(ValueError):private_plan_file(config,self.project,self.state)
        with self.assertRaises(ValueError):validate_plan({**self.plan,"image_id":"python:latest"},self.project)
        with self.assertRaises(ValueError):validate_plan({**self.plan,"docker_socket":"tcp://example.invalid"},self.project)

    def test_docker_command_only_readonly_source_local_image_and_no_network(self):
        local=object.__new__(LocalDocker)
        local.plan=self.plan;local.prefix=["/usr/bin/docker","--config","/tmp/fixture","--host","unix:///fixture"]
        check=self.plan["checks"][0]
        command=local.command("fixture",self.repo,check)
        for flag in ("--pull=never","--network=none","--read-only","--cap-drop=ALL","--security-opt=no-new-privileges","--log-driver=none"):
            self.assertIn(flag,command)
        self.assertIn(f"type=bind,source={self.repo.resolve()},target=/input,readonly",command)
        self.assertIn(self.plan["image_id"],command)
        self.assertEqual(command[-len(check["argv"]):],check["argv"])
        self.assertNotIn("--privileged",command)
        self.assertNotIn(self.state.as_posix(),command)

    def test_executor_subprocess_output_bounded_and_cleanup(self):
        stub=self.root/"fake_docker.py"
        stub.write_text("import sys\nif sys.argv[1]=='run': print('x'*100000)\n")
        local=object.__new__(LocalDocker)
        local.plan=self.plan
        local.prefix=[sys.executable,str(stub)]
        local.env={}
        result=local.run(self.repo,self.plan["checks"][0],name="fixture")
        self.assertEqual(result["status"],"passed")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertLessEqual(len(result["output_tail"]),32*1024)

    def test_executor_timeout_cleans_exact_container_name(self):
        stub=self.root/"fake_docker.py"
        stub.write_text("import sys,time\nif sys.argv[1]=='run': time.sleep(10)\n")
        local=object.__new__(LocalDocker)
        local.plan=self.plan;local.prefix=[sys.executable,str(stub)]
        local.env={}
        check={**self.plan["checks"][0],"timeout_seconds":1}
        with patch.object(local,"cleanup",return_value=True) as cleanup:
            result=local.run(self.repo,check,name="fixture")
        self.assertEqual(result["status"],"timeout")
        cleanup.assert_called_once_with("fixture")

    def test_cli_preview_uses_private_plan_without_docker(self):
        config=self.root/"config.json"
        config.write_text(json.dumps({"state":str(self.state),"projects":[{"name":"sample","path":str(self.repo)}]}))
        config.chmod(0o600)
        plan=self.root/"plan.json";plan.write_text(json.dumps({**self.plan,"enabled":False}));plan.chmod(0o600)
        result=subprocess.run([sys.executable,"-m","kikiops","--config",str(config),"validate-local","sample",
                               "--plan",str(plan),"--candidate",self.head,"--base",self.base,"--targeted"],
                              capture_output=True,text=True,check=True)
        report=json.loads(result.stdout)
        self.assertEqual(report["status"],"planned")
        self.assertEqual(report["mode"],"targeted")
        self.assertFalse(self.state.exists())

    def test_docker_fingerprint_uses_minimal_metadata_and_rejects_volumes(self):
        local=object.__new__(LocalDocker);local.plan=self.plan
        with patch.object(local,"read",side_effect=[self.plan["image_id"]+"|linux|amd64|null","engine|version|linux|amd64|kernel"]) as read:
            self.assertEqual(local.fingerprint()["image"],self.plan["image_id"])
            self.assertNotIn("{{json .}}",read.call_args_list[0].args[0])
        with patch.object(local,"read",return_value=self.plan["image_id"]+'|linux|amd64|{"/data":{}}'):
            with self.assertRaises(ValueError):local.fingerprint()


if __name__=="__main__":unittest.main()
