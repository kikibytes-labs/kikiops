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
from kikiops.local_validation import digest, run_local, validate_plan, select_checks, private_plan_file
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

    def test_a_fresh_run_reuses_no_earlier_result(self):
        self.run_plan();report=self.run_plan(fresh=True)
        self.assertEqual(len(self.calls),6);self.assertFalse(any(c["cached"] for c in report["checks"]))
        with self.assertRaises(ValueError):self.run_plan(fresh=True,execute=False)

    def test_only_named_approved_checks_run_and_unclear_names_are_refused(self):
        report=self.run_plan(candidate=self.base,checks=["docs"])
        self.assertEqual([c["name"] for c in report["checks"]],["docs"]);self.assertEqual(report["mode"],"targeted")
        for checks in ([],["missing"],["docs","docs"],["docs","missing"],"docs",5,[["docs"]]):
            with self.subTest(checks=checks),self.assertRaises(ValueError):self.run_plan(checks=checks)

    def test_workspace_execution_is_explicit_boolean_and_defaults_denied(self):
        self.assertIs(validate_plan(self.plan,self.project)["workspace_exec"],False)
        self.assertIs(validate_plan({**self.plan,"workspace_exec":True},self.project)["workspace_exec"],True)
        for value in (1,0,"true",None,[]):
            with self.subTest(value=value),self.assertRaises(ValueError):
                validate_plan({**self.plan,"workspace_exec":value},self.project)

    def test_workspace_execution_policy_invalidates_test_evidence(self):
        self.run_plan()
        report=self.run_plan(plan={**self.plan,"workspace_exec":True})
        self.assertEqual(len(self.calls),6)
        self.assertFalse(any(c["cached"] for c in report["checks"]))
        cached=self.run_plan(plan={**self.plan,"workspace_exec":True})
        self.assertTrue(all(c["cached"] for c in cached["checks"]))

    def test_mount_guard_blocks_mismatched_missing_and_duplicate_mounts(self):
        local=self.docker_fixture()
        mounts=self.root/"mountinfo"
        def line(target,options):
            return f"20 1 0:20 / {target} {options} - tmpfs tmpfs rw\n"
        for executable in (False,True):
            local.plan={**self.plan,"workspace_exec":executable}
            workspace="rw,nosuid,nodev"+("" if executable else ",noexec")
            good=line("/tmp","rw,nosuid,nodev,noexec")+line("/workspace",workspace)
            cases=[(good,0),(line("/workspace",workspace),125),
                   (good+line("/workspace",workspace),125),
                   (good.replace("/tmp rw,nosuid,nodev,noexec","/tmp rw,nosuid,nodev"),125),
                   (good.replace("/workspace "+workspace,"/workspace ro,nosuid,nodev,noexec"),125),
                   (good.replace("/workspace "+workspace,"/workspace "+("rw,nosuid,nodev,noexec" if executable else "rw,nosuid,nodev")),125),
                   (good.replace("nodev","dev"),125)]
            for contents,expected in cases:
                with self.subTest(executable=executable,contents=contents):
                    mounts.write_text(contents)
                    guard=local._mount_guard().replace("/proc/self/mountinfo",str(mounts))
                    result=subprocess.run(["/bin/sh","-c",guard+"printf permitted"],capture_output=True)
                    self.assertEqual(result.returncode,expected,result.stderr)
                    self.assertEqual(result.stdout,b"permitted" if expected==0 else b"")

    def test_command_preserves_noexec_tmp_and_scopes_execution_to_workspace(self):
        local=self.docker_fixture()
        for executable in (False,True):
            local.plan={**self.plan,"workspace_exec":executable}
            command=local.command("fixture",self.repo,self.plan["checks"][0])
            mounts=[command[i+1] for i,value in enumerate(command[:-1]) if value=="--tmpfs"]
            self.assertIn("/tmp:rw,nosuid,nodev,noexec,size=256m",mounts)
            workspace=next(x for x in mounts if x.startswith("/workspace:"))
            self.assertIn(",exec," if executable else ",noexec,",workspace)
            self.assertIn("TMPDIR=/workspace/.kikiops-test-tmp" if executable else "TMPDIR=/tmp",command)
            for flag in ("--read-only","--cap-drop=ALL","--security-opt=no-new-privileges","--network=none"):
                self.assertIn(flag,command)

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

    def docker_fixture(self):
        local=object.__new__(LocalDocker)
        local.plan=self.plan;local.root=self.root;local.env={}
        local.prefix=[sys.executable,str(self.root/"fake_docker.py")]
        return local

    def private_source(self):
        source=self.root/"snapshot"
        materialize(self.project,self.head,source,max_bytes=32*1024*1024)
        return source

    def test_executor_transfers_private_bytes_and_modes_without_host_bind(self):
        source=self.private_source()
        stub=self.root/"fake_docker.py"
        stub.write_text("import json,sys,tarfile\n"
                        "if sys.argv[1]=='run':\n"
                        " assert '--mount' not in sys.argv and '--interactive' in sys.argv\n"
                        " with tarfile.open(fileobj=sys.stdin.buffer,mode='r|') as archive:\n"
                        "  entries=[(m.name,m.mode,m.uid,m.gid,archive.extractfile(m).read().decode() if m.isfile() else None) for m in archive]\n"
                        " print(json.dumps(entries))\n")
        before={str(p.relative_to(source)):(p.stat().st_mode,p.read_bytes()) for p in source.rglob('*') if p.is_file()}
        result=self.docker_fixture().run(source,self.plan["checks"][0],name="fixture")
        self.assertEqual(result["status"],"passed",result)
        entries={row[0]:row[1:] for row in json.loads(result["output_tail"])}
        self.assertEqual(entries["included.txt"],[0o600,0,0,"committed fixture\n"])
        self.assertEqual(entries["run.sh"],[0o700,0,0,"#!/bin/sh\n"])
        self.assertEqual(entries["docs"],[0o700,0,0,None])
        self.assertEqual(before,{str(p.relative_to(source)):(p.stat().st_mode,p.read_bytes()) for p in source.rglob('*') if p.is_file()})

    def test_executor_refuses_unsafe_or_oversized_source_before_start(self):
        source=self.private_source();local=self.docker_fixture()
        bad=source/"unsafe"
        for kind in ("symlink","hardlink","public","oversized"):
            with self.subTest(kind=kind):
                if kind=="symlink":bad.symlink_to(source/"included.txt")
                elif kind=="hardlink":os.link(source/"included.txt",bad)
                else:
                    bad.write_bytes(b"x"*(1024*1024+1) if kind=="oversized" else b"x")
                    bad.chmod(0o644 if kind=="public" else 0o600)
                local.plan={**self.plan,"max_snapshot_mb":1}
                with patch("kikiops.local_executor.subprocess.Popen",side_effect=AssertionError("must not execute")) as start:
                    result=local.run(source,self.plan["checks"][0],name="fixture")
                self.assertEqual(result["status"],"blocked")
                self.assertTrue(result["cleanup_confirmed"])
                start.assert_not_called();bad.unlink()

    def test_archive_capacity_and_file_limit_block_before_start(self):
        source=self.private_source();local=self.docker_fixture()
        for failure in (patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=0)),
                        patch("kikiops.local_executor.MAX_SNAPSHOT_FILES",1)):
            with failure,patch("kikiops.local_executor.subprocess.Popen",side_effect=AssertionError("must not execute")) as start:
                result=local.run(source,self.plan["checks"][0],name="fixture")
            self.assertEqual(result["status"],"blocked")
            start.assert_not_called()

    def test_docker_command_only_readonly_source_local_image_and_no_network(self):
        local=object.__new__(LocalDocker)
        local.plan=self.plan;local.prefix=["/usr/bin/docker","--config","/tmp/fixture","--host","unix:///fixture"]
        check=self.plan["checks"][0]
        command=local.command("fixture",self.repo,check)
        for flag in ("--pull=never","--network=none","--read-only","--cap-drop=ALL","--security-opt=no-new-privileges","--log-driver=none"):
            self.assertIn(flag,command)
        self.assertNotIn("--mount",command)
        self.assertNotIn(str(self.repo.resolve()),command)
        self.assertIn(self.plan["image_id"],command)
        self.assertEqual(command[-len(check["argv"]):],check["argv"])
        self.assertNotIn("--privileged",command)
        self.assertNotIn(self.state.as_posix(),command)

    def test_executor_subprocess_output_bounded_and_cleanup(self):
        stub=self.root/"fake_docker.py"
        stub.write_text("import sys\nif sys.argv[1]=='run': print('x'*100000)\n")
        local=object.__new__(LocalDocker)
        local.plan=self.plan;local.root=self.root
        local.prefix=[sys.executable,str(stub)]
        local.env={}
        result=local.run(self.private_source(),self.plan["checks"][0],name="fixture")
        self.assertEqual(result["status"],"passed")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertLessEqual(len(result["output_tail"]),32*1024)

    def test_executor_timeout_cleans_exact_container_name(self):
        stub=self.root/"fake_docker.py"
        stub.write_text("import sys,time\nif sys.argv[1]=='run': time.sleep(10)\n")
        local=object.__new__(LocalDocker)
        local.plan=self.plan;local.root=self.root;local.prefix=[sys.executable,str(stub)]
        local.env={}
        check={**self.plan["checks"][0],"timeout_seconds":1}
        with patch.object(local,"cleanup",return_value=True) as cleanup:
            result=local.run(self.private_source(),check,name="fixture")
        self.assertEqual(result["status"],"timeout")
        cleanup.assert_called_once_with("fixture")

    def stopped(self,stub,*,during="wait",cleaned=True):
        """Run one check through the real executor and stop it like Ctrl-C or SIGTERM does."""
        import subprocess as processes
        (self.root/"fake_docker.py").write_text(stub);local=self.docker_fixture();real=processes.Popen.wait;left=[1]
        def wait(process,timeout=None):
            if left and timeout==10:left.pop();raise KeyboardInterrupt
            return real(process,timeout=timeout)
        def executor(plan,root):
            local.root=root;return local
        popen=processes.Popen
        def start(command,*args,**options):
            if "run" in command:raise KeyboardInterrupt
            return popen(command,*args,**options)
        where={"wait":patch.object(processes.Popen,"wait",wait),"archive":patch.object(local,"_archive",side_effect=KeyboardInterrupt),
               "start":patch("kikiops.local_executor.subprocess.Popen",side_effect=start)}[during]
        with patch.object(local,"fingerprint",return_value={"engine":"fixture"}),patch.object(local,"cleanup",return_value=cleaned),where,self.assertRaises(KeyboardInterrupt):
            run_local(self.project,self.state,self.plan,self.head,self.base,execute=True,executor_factory=executor)
        return (self.state/"validation"/"active.json").exists()

    def test_ordinary_stop_forgets_the_container_only_once_it_is_gone(self):
        sleeping="import sys,time\nif sys.argv[1]=='run': time.sleep(10)\n"
        for during,cleaned,kept in (("wait",True,False),("archive",True,False),("wait",False,True),("start",True,True)):
            with self.subTest(during=during,cleaned=cleaned):
                self.assertEqual(self.stopped(sleeping,during=during,cleaned=cleaned),kept)
                if kept:
                    with self.assertRaisesRegex(ValueError,"cleanup is unconfirmed"):self.run_plan(retry_failed=True)
                    (self.state/"validation"/"active.json").unlink()
                else:self.assertEqual(self.run_plan(retry_failed=True)["status"],"full_passed")
                for receipt in (self.state/"validation").glob("*.json"):receipt.unlink()

    LIMITS={"cpus":2,"memory_mb":2048,"pids":128,"workspace_mb":512}

    def side_by_side(self,checks=3,cpus=8,memory_mb=8192,**limits):
        """Several checks at once, each with the plan's limits or its own."""
        self.plan["parallel"]={"checks":checks,"cpus":cpus,"memory_mb":memory_mb}
        for check in self.plan["checks"]:
            if check["name"] in limits:check["resources"]={**self.LIMITS,**limits[check["name"]]}

    def busy(self,seconds=None,statuses=None,alone=None):
        """An executor whose checks take time and record what ran beside them."""
        import threading,time
        lock=threading.Lock();test=self
        class Busy(FakeExecutor):
            running={};most=[];order=[]
            def run(self,source,check,*,name,stop=None):
                limits=check.get("resources",test.plan["resources"])
                with lock:
                    self.running[name]=limits;beside=len(self.running)-1;self.order.append(check["name"])
                    self.most.append((len(self.running),sum(l["cpus"] for l in self.running.values()),sum(l["memory_mb"] for l in self.running.values())))
                time.sleep((seconds or {}).get(check["name"],0.1))
                with lock:del self.running[name]
                status=(alone if alone and self.order.count(check["name"])>1 else statuses or {}).get(check["name"],"passed")
                return {"status":status,"exit_code":0 if status=="passed" else 1,"output_tail":"","cleanup_confirmed":True}
        Busy.running={};Busy.most=[];Busy.order=[];self.fake=Busy(self.calls);return self.fake

    def brief(self,report):return report["status"],[(c["name"],c["status"]) for c in report["checks"]]

    def fresh_receipts(self):
        for receipt in (self.state/"validation").glob("*.json"):receipt.unlink()

    def test_side_by_side_needs_explicit_bounds_that_every_check_fits(self):
        before=digest(validate_plan(self.plan,self.project));bound={"checks":2,"cpus":4,"memory_mb":4096}
        self.assertEqual(digest(validate_plan({**self.plan,"parallel":{**bound,"checks":1}},self.project)),before)
        self.assertEqual(validate_plan({**self.plan,"parallel":bound},self.project)["parallel"],bound)
        for bad in (None,2,{},{**bound,"checks":0},{**bound,"checks":9},{**bound,"checks":True},{**bound,"cpus":1},{**bound,"memory_mb":2047},{**bound,"extra":1}):
            with self.subTest(bad=bad),self.assertRaises(ValueError):validate_plan({**self.plan,"parallel":bad},self.project)
        for bad in (None,{},{**self.LIMITS,"cpus":9},{**self.LIMITS,"memory_mb":512},{**self.LIMITS,"workspace_mb":32},{**self.LIMITS,"extra":1}):
            checks=[{**self.plan["checks"][0],"resources":bad},*self.plan["checks"][1:]]
            with self.subTest(limits=bad),self.assertRaises(ValueError):validate_plan({**self.plan,"checks":checks},self.project)

    def test_running_checks_never_exceed_the_bounds_and_each_keeps_its_limits(self):
        self.side_by_side(checks=2);self.busy();self.run_plan();self.assertEqual(max(m[0] for m in self.fake.most),2);self.fresh_receipts()
        self.side_by_side(checks=3,cpus=5,core={"cpus":4,"memory_mb":4096},docs={"cpus":1,"memory_mb":1024});self.busy();report=self.run_plan()
        self.assertEqual(report["status"],"full_passed");self.assertEqual(max(m[1] for m in self.fake.most),5);self.fresh_receipts()
        self.side_by_side(checks=3,memory_mb=4096,core={"memory_mb":4096},docs={"memory_mb":1024});self.busy();self.run_plan()
        self.assertLessEqual(max(m[2] for m in self.fake.most),4096);self.assertEqual(self.fake.order[0],"core")
        local=self.docker_fixture();command=local.command("x",self.root,{**self.plan["checks"][0],"resources":{**self.LIMITS,"cpus":3,"memory_mb":1024}})
        self.assertEqual(command[command.index("--cpu-quota")+1],"300000");self.assertEqual(command[command.index("--memory")+1],"1024m");self.assertIn('= "300000 100000"'," ".join(command))

    def test_the_answer_is_the_same_whichever_check_finishes_first(self):
        for statuses in ({},{"core":"failed"},{"docs":"blocked"},{"core":"blocked","app":"failed"},{"docs":"failed","app":"blocked"}):
            self.plan.pop("parallel",None);self.busy(statuses=statuses);wanted=self.brief(self.run_plan());self.fresh_receipts();self.side_by_side()
            for slow in ("core","docs","app"):
                with self.subTest(statuses=statuses,slow=slow):
                    self.busy({slow:0.3},statuses);self.assertEqual(self.brief(self.run_plan()),wanted);self.fresh_receipts()

    def test_a_timeout_beside_other_checks_counts_only_if_the_check_also_times_out_alone(self):
        self.side_by_side()
        for alone,status in (("passed","full_passed"),("timeout","incomplete")):
            fake=self.busy(statuses={"docs":"timeout"},alone={"docs":alone});report=self.run_plan()
            self.assertEqual((report["status"],report["checks"][1]["status"]),(status,alone));self.assertEqual(fake.order.count("docs"),2)
            self.assertEqual(fake.most[-1][0],1);self.fresh_receipts()

    def test_a_timeout_that_never_got_its_second_look_is_never_found_later(self):
        self.side_by_side()
        # The machine failed before that second look, so nobody knows.
        self.busy(statuses={"core":"timeout","app":"blocked"});self.assertEqual(self.brief(self.run_plan()),("incomplete",[("core","not_run"),("docs","passed"),("app","blocked")]))
        saved=lambda:{json.loads(p.read_text())["check"]:json.loads(p.read_text())["status"] for p in (self.state/"validation").glob("*.json") if not p.name.startswith("active")}
        self.assertEqual(saved(),{"docs":"passed","app":"blocked"});self.busy();report=self.run_plan()
        self.assertEqual([c["status"] for c in report["checks"]],["passed","passed","blocked"]);self.assertEqual(self.fake.order,["core"]);self.fresh_receipts()
        # A stop between the two looks leaves none either.
        real=self.busy(statuses={"core":"timeout"}).run
        def run(source,check,**options):
            if "core" in self.fake.order and check["name"]=="core":raise KeyboardInterrupt
            return real(source,check,**options)
        self.fake.run=run
        with self.assertRaises(KeyboardInterrupt):self.run_plan()
        self.assertEqual(saved()["core"],"interrupted")

    def test_ordinary_stop_ends_every_container_and_keeps_only_unconfirmed_markers(self):
        import subprocess as processes,threading
        stub="import sys,time\nif sys.argv[1]=='run': time.sleep(30)\n"
        for kept in (set(),{1}):
            with self.subTest(kept=kept):
                (self.root/"fake_docker.py").write_text(stub);local=self.docker_fixture();self.side_by_side();started=[];names=[];all_running=threading.Event();popen=processes.Popen
                def start(command,*args,**options):
                    p=popen(command,*args,**options)
                    if "run" in command:
                        started.append(p);names.append(command[command.index("--name")+1])
                        if len(started)==3:all_running.set()
                    return p
                def executor(plan,root):local.root=root;return local
                def interrupted(running,**options):all_running.wait(10);raise KeyboardInterrupt
                with patch.object(local,"fingerprint",return_value={"engine":"fixture"}),patch.object(local,"cleanup",side_effect=lambda name:names.index(name) not in kept),\
                        patch("kikiops.local_executor.subprocess.Popen",side_effect=start),patch("kikiops.local_validation.wait",interrupted),self.assertRaises(KeyboardInterrupt):
                    run_local(self.project,self.state,self.plan,self.head,self.base,execute=True,executor_factory=executor)
                self.assertEqual(len(started),3);self.assertTrue(all(p.poll() is not None for p in started))
                markers=list((self.state/"validation").glob("active*.json"));self.assertEqual({json.loads(m.read_text())["container"] for m in markers},{names[n] for n in kept})
                if kept:
                    self.busy()
                    with self.assertRaisesRegex(ValueError,"cleanup is unconfirmed"):self.run_plan(retry_failed=True)
                self.fresh_receipts()

    def test_hard_kill_leaves_a_marker_for_every_running_container(self):
        self.side_by_side(checks=2);plan=self.root/"plan.json";plan.write_text(json.dumps(self.plan))
        script=("import json,os,sys,time,threading\nfrom pathlib import Path\nfrom kikiops.config import Project,ROLES\nfrom kikiops.local_validation import run_local\n"
                "both=threading.Barrier(2)\nclass E:\n def __init__(s,*a):pass\n def fingerprint(s):return {'engine':'x'}\n def run(s,*a,**k):both.wait(10);os._exit(9)\n"
                f"run_local(Project('sample',Path({str(self.repo)!r}),'example/example','main',ROLES),Path({str(self.state)!r}),json.loads(Path({str(plan)!r}).read_text()),{self.head!r},{self.base!r},execute=True,executor_factory=E)")
        self.assertEqual(subprocess.run([sys.executable,"-c",script],cwd=Path(__file__).resolve().parents[1]).returncode,9)
        markers=sorted((self.state/"validation").glob("active*.json"));self.assertEqual([m.name for m in markers],["active-1.json","active.json"]);markers[1].unlink()
        with self.assertRaisesRegex(ValueError,"cleanup is unconfirmed"):self.run_plan(retry_failed=True)
        markers[0].unlink();self.busy();self.assertEqual(self.run_plan(retry_failed=True)["status"],"full_passed")

    def test_changed_files_reach_a_check_only_as_one_bounded_argument(self):
        checks=lambda *argv:{**self.plan,"checks":[{**self.plan["checks"][0],"argv":["/usr/bin/test",*argv]}]}
        for bad in (checks("--files={changed_paths}"),{**self.plan,"format":{"argv":["/fmt"],"timeout_seconds":5}},{**self.plan,"format":{"argv":["fmt","{changed_paths}"],"timeout_seconds":5}},
                    {**self.plan,"format":{"argv":["/fmt","{changed_paths}"],"timeout_seconds":601}},{**self.plan,"format":None}):
            with self.assertRaises(ValueError):validate_plan(bad,self.project)
        self.plan=checks("{changed_paths}");seen=[];real=self.fake.run
        def run(source,check,**options):seen.append(check["argv"]);return real(source,check,**options)
        self.fake.run=run;self.assertEqual(self.run_plan()["status"],"full_passed");self.assertEqual(seen,[["/usr/bin/test",'["docs/readme.md"]']])
        # Without a base nobody knows what changed, so the check could only pass by doing nothing.
        with self.assertRaisesRegex(ValueError,"on top of its base"):run_local(self.project,self.state,self.plan,self.head,None,execute=True,executor_factory=lambda *a:self.fake)
        from kikiops.local_validation import with_changed
        for names in ([f"f{n}" for n in range(101)],["x"*200+str(n) for n in range(90)],["../x"],["a\nb"]):
            with self.assertRaises(ValueError):with_changed(self.plan["checks"][0],names)

    def test_a_report_is_full_only_with_every_check_except_the_nightly_ones(self):
        from kikiops.validation_queue import compact
        self.plan["nightly_checks"]=["docs"];plan=validate_plan(self.plan,self.project);report=self.run_plan();accept=lambda r:compact(r,plan,self.project,self.head,self.base,evidence_only=False)
        self.assertEqual(self.brief(accept(report)),("full_passed",[("core","passed"),("app","passed")]))
        for kept in (["core"],["app"],["app","core"]):
            with self.subTest(kept=kept),self.assertRaisesRegex(ValueError,"all configured checks"):accept({**report,"checks":[c for name in kept for c in report["checks"] if c["name"]==name]})
        # A repair of a nightly check runs it as well. Alone it is not a full run.
        run=lambda *names:run_local(self.project,self.state,self.plan,self.head,self.base,execute=True,checks=list(names),executor_factory=lambda *a:self.fake)
        self.assertEqual(accept(run("core","docs","app"))["status"],"full_passed");self.assertEqual(accept(run("core","docs"))["status"],"targeted_passed")

    def test_known_gaps_are_bounded_operator_text(self):
        gap={"name":"device-build","reason":"No device tools here","covered_by":"The release build"}
        self.assertEqual(validate_plan({**self.plan,"known_gaps":[gap]},self.project)["known_gaps"],[gap])
        self.assertNotIn("known_gaps",validate_plan({**self.plan,"known_gaps":[]},self.project))
        for bad in (None,"none",[gap,gap],[{**gap,"reason":""}],[{**gap,"reason":"a\nb"}],[{**gap,"reason":"x"*301}],[{**gap,"passed":True}],[{"name":"x"}],
                    [{**gap,"name":str(n)} for n in range(11)],[{**gap,"reason":7}]):
            with self.subTest(bad=bad),self.assertRaises(ValueError):validate_plan({**self.plan,"known_gaps":bad},self.project)

    def test_stalled_archive_consumer_times_out_and_private_archive_closes(self):
        stub=self.root/"fake_docker.py"
        stub.write_text("import sys,time\nif sys.argv[1]=='run': sys.stdin.buffer.read(1);time.sleep(10)\n")
        source=self.private_source()
        (source/"larger").write_bytes(b"x"*(1024*1024));(source/"larger").chmod(0o600)
        local=self.docker_fixture();archives=[]
        create=tempfile.TemporaryFile
        def temporary(**kw):
            stream=create(**kw);archives.append(stream);return stream
        with patch("kikiops.local_executor.tempfile.TemporaryFile",side_effect=temporary),patch.object(local,"cleanup",return_value=True) as cleanup:
            result=local.run(source,{**self.plan["checks"][0],"timeout_seconds":1},name="stalled")
        self.assertEqual(result["status"],"timeout")
        self.assertTrue(all(f.closed for f in archives));cleanup.assert_called_once_with("stalled")

    def test_archive_close_error_after_spawn_requires_process_and_container_cleanup(self):
        import signal
        stub=self.root/"fake_docker.py"
        stub.write_text("import sys,time\nif sys.argv[1]=='run': time.sleep(10)\n")
        source=self.private_source();local=self.docker_fixture();processes=[]
        create=tempfile.TemporaryFile;spawn=subprocess.Popen
        class CloseError:
            def __init__(self,**kw):self.file=create(**kw)
            def __enter__(self):return self.file
            def __exit__(self,*args):self.file.close();raise OSError("synthetic close failure")
        def start(*args,**kwargs):
            child=spawn(*args,**kwargs);processes.append(child);return child
        try:
            with patch("kikiops.local_executor.tempfile.TemporaryFile",side_effect=CloseError),patch("kikiops.local_executor.subprocess.Popen",side_effect=start),patch.object(local,"cleanup",return_value=True) as cleanup:
                result=local.run(source,self.plan["checks"][0],name="close-failure")
            self.assertEqual(result["status"],"blocked")
            cleanup.assert_called_once_with("close-failure")
            self.assertIsNotNone(processes[0].poll())
        finally:
            for child in processes:
                if child.poll() is None:os.killpg(child.pid,signal.SIGKILL);child.wait(timeout=3)
                if child.stdout:child.stdout.close()

    def test_archive_space_includes_long_paths_and_padding(self):
        import tarfile
        source=self.private_source()
        long=source/("n"*180);long.write_bytes(b"x");long.chmod(0o600)
        local=self.docker_fixture()
        with tempfile.TemporaryFile(dir=self.root) as stream,patch("kikiops.local_executor.storage_preflight") as capacity:
            local._archive(source,stream)
            actual=os.fstat(stream.fileno()).st_size
            self.assertLessEqual(actual,capacity.call_args.kwargs["required_bytes"])
            with tarfile.open(fileobj=stream) as archive:
                self.assertEqual(archive.extractfile("n"*180).read(),b"x")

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

    def test_archive_capacity_includes_two_end_blocks_before_rounding(self):
        source=self.root/"boundary";source.mkdir(mode=0o700)
        target=source/"fixture.txt";target.write_bytes(b"x"*9216);target.chmod(0o600)
        local=self.docker_fixture()
        with tempfile.TemporaryFile(dir=self.root) as stream,patch("kikiops.local_executor.storage_preflight") as capacity:
            local._archive(source,stream)
            self.assertLessEqual(os.fstat(stream.fileno()).st_size,capacity.call_args.kwargs["required_bytes"])

    def engine_metadata(self):
        return {"ID":"engine","ServerVersion":"version","OSType":"linux","Architecture":"arm64","KernelVersion":"kernel",
                "CgroupDriver":"systemd","CgroupVersion":"2","SecurityOptions":["name=rootless","name=seccomp,profile=builtin","name=cgroupns"],
                "MemoryLimit":True,"SwapLimit":True,"PidsLimit":True,"CPUCfsQuota":True,"CPUCfsPeriod":True}

    def test_engine_without_required_enforcement_is_rejected(self):
        local=self.docker_fixture()
        for key,value in (("CgroupDriver","none"),("CgroupVersion","1"),("MemoryLimit",False),
                          ("SwapLimit",False),("PidsLimit",False),("CPUCfsQuota",False),("CPUCfsPeriod",False),
                          ("SecurityOptions",["name=rootless"])):
            with self.subTest(key=key),patch.object(local,"read",side_effect=[self.plan["image_id"]+"|linux|arm64|null",
                    json.dumps({**self.engine_metadata(),key:value})]):
                with self.assertRaises(ValueError):local.fingerprint()

    def test_docker_fingerprint_uses_minimal_metadata_and_rejects_volumes(self):
        local=object.__new__(LocalDocker);local.plan=self.plan
        with patch.object(local,"read",side_effect=[self.plan["image_id"]+"|linux|amd64|null",json.dumps(self.engine_metadata())]) as read:
            self.assertEqual(local.fingerprint()["image"],self.plan["image_id"])
            self.assertNotIn("{{json .}}",read.call_args_list[0].args[0])
        with patch.object(local,"read",return_value=self.plan["image_id"]+'|linux|amd64|{"/data":{}}'):
            with self.assertRaises(ValueError):local.fingerprint()


if __name__=="__main__":unittest.main()
