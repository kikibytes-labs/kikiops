"""Index evidence crosses the sandbox boundary; use actual Git, not source scans."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tests import test_local_validation as fixtures
from tests.test_local_validation import FakeExecutor
from kikiops import validation_snapshot
from kikiops.local_validation import validate_plan
from kikiops.revisions import local_objects


class IndexValidationTest(fixtures.LocalValidationTest):
    # Reuse fixtures without rerunning the parent's entire suite.
    def evidence(self):
        return validation_snapshot.index_evidence(self.project,self.head)

    def indexed(self):
        local=self.docker_fixture()
        local.plan={**self.plan,"git_index":True}
        return local

    def extract(self,local,source,evidence):
        target=self.root/"container";target.mkdir(mode=0o700)
        with tempfile.TemporaryFile(dir=self.root) as stream:
            local._archive(source,stream,index=evidence)
            with tarfile.open(fileobj=stream) as archive:
                archive.extractall(target,filter="data")
        return target

    def setup_index(self,local,target,evidence):
        command=local._index_setup(evidence)
        return subprocess.run(["/bin/sh","-c",command+"printf ready"],cwd=target,
                              env={"PATH":"/usr/bin:/bin","HOME":str(self.root/"empty-home")},capture_output=True)

    def test_index_policy_explicit_bounded_and_no_default_permission(self):
        self.assertIs(validate_plan(self.plan,self.project)["git_index"],False)
        self.assertIs(validate_plan({**self.plan,"git_index":True},self.project)["git_index"],True)
        for value in (1,0,"true",None,[]):
            with self.subTest(value=value),self.assertRaises(ValueError):
                validate_plan({**self.plan,"git_index":value},self.project)

    def test_actual_index_preserves_modes_paths_and_ignore_behavior_without_history(self):
        (self.repo/".gitignore").write_text("scratch-output/\n")
        self.git("add",".");self.commit("ignore fixture")
        self.head=self.git("rev-parse","HEAD").decode().strip()
        source=self.private_source();evidence=self.evidence();local=self.indexed()
        target=self.extract(local,source,evidence)
        result=self.setup_index(local,target,evidence)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stdout,b"ready")
        def git(*args):
            return subprocess.run(["git","-C",str(target),*args],capture_output=True)
        self.assertEqual(git("ls-files","--stage","-z").stdout,self.git("ls-files","--stage","-z"))
        self.assertEqual(git("check-ignore","--no-index","scratch-output/file").returncode,0)
        self.assertEqual(git("write-tree","--missing-ok").stdout.strip().decode(),evidence["tree"])
        self.assertNotEqual(git("rev-parse","--verify","HEAD").returncode,0)
        self.assertEqual(git("remote").stdout,b"")
        self.assertFalse((target/".git"/"hooks").exists())
        self.assertTrue((target/".git"/"kikiops-index-only").is_file())
        self.assertFalse((target/".kikiops-index").exists())
        # Index-only trees cannot certify complete history.
        from dataclasses import replace
        self.assertFalse(local_objects(replace(self.project,path=target),[self.head],complete_history=True))
        self.assertFalse((source/".git").exists())

    def test_mismatched_tree_rejected_before_user_check(self):
        source=self.private_source();evidence=self.evidence();evidence["tree"]="a"*40
        local=self.indexed();target=self.extract(local,source,evidence)
        result=self.setup_index(local,target,evidence)
        self.assertNotEqual(result.returncode,0)
        self.assertNotIn(b"ready",result.stdout)

    def test_manifest_missing_extra_wrong_blob_or_mode_never_starts(self):
        source=self.private_source();original=self.evidence()
        changes=[]
        value=deepcopy(original);value["entries"].pop();changes.append(value)
        value=deepcopy(original);value["entries"].append(["extra.txt","100644","a"*40]);changes.append(value)
        value=deepcopy(original);value["entries"][0][2]="a"*40;changes.append(value)
        value=deepcopy(original);value["entries"][0][1]="100755";changes.append(value)
        value=deepcopy(original);value["entries"][0][0]="../escape";changes.append(value)
        value=deepcopy(original);value["entries"].append(value["entries"][0]);changes.append(value)
        for evidence in changes:
            with self.subTest(evidence=evidence),patch("kikiops.local_executor.subprocess.Popen") as start:
                result=self.indexed().run(source,self.plan["checks"][0],name="fixture",index=evidence)
                self.assertEqual(result["status"],"blocked")
                self.assertTrue(result["cleanup_confirmed"])
                start.assert_not_called()

    def test_source_and_metadata_collisions_fail_before_start(self):
        source=self.private_source();evidence=self.evidence()
        for name in (".kikiops-index",".KIKIOPS-INDEX",".git"):
            with self.subTest(name=name):
                path=source/name;path.write_text("untrusted");path.chmod(0o600)
                with patch("kikiops.local_executor.subprocess.Popen") as start:
                    result=self.indexed().run(source,self.plan["checks"][0],name="fixture",index=evidence)
                self.assertEqual(result["status"],"blocked");start.assert_not_called();path.unlink()

    def test_index_required_only_under_approved_policy(self):
        source=self.private_source();evidence=self.evidence()
        for local,index in ((self.indexed(),None),(self.docker_fixture(),evidence)):
            with patch("kikiops.local_executor.subprocess.Popen") as start:
                result=local.run(source,self.plan["checks"][0],name="fixture",index=index)
            self.assertEqual(result["status"],"blocked");start.assert_not_called()

    def test_metadata_included_in_archive_storage_preflight(self):
        source=self.private_source();local=self.indexed()
        with tempfile.TemporaryFile(dir=self.root) as stream,patch("kikiops.local_executor.storage_preflight") as capacity:
            local._archive(source,stream,index=self.evidence())
            self.assertLessEqual(os.fstat(stream.fileno()).st_size,capacity.call_args.kwargs["required_bytes"])
            with tarfile.open(fileobj=stream) as archive:
                self.assertTrue(archive.extractfile(".kikiops-index").read())

    def test_opt_in_changes_receipts_and_passes_exact_controller_evidence(self):
        self.run_plan()
        observed=[]
        class IndexedExecutor(FakeExecutor):
            def run(executor,source,check,*,name,index):
                observed.append(index)
                return super().run(source,check,name=name)
        self.fake=IndexedExecutor(self.calls)
        report=self.run_plan(plan={**self.plan,"git_index":True})
        self.assertEqual(report["status"],"full_passed")
        self.assertEqual(observed,[self.evidence()]*3)
        self.assertFalse(any(c["cached"] for c in report["checks"]))
        self.assertEqual(list((self.state/"validation").glob("validation-*/")),[])

    def test_complete_history_rejects_missing_ancestor_tree_and_blob(self):
        self.assertTrue(local_objects(self.project,[self.head],complete_history=True))
        objects=[self.base,self.git("rev-parse",self.base+"^{tree}").decode().strip(),
                 self.git("rev-parse",self.base+":docs/readme.md").decode().strip()]
        for oid in objects:
            with self.subTest(oid=oid):
                path=self.repo/".git"/"objects"/oid[:2]/oid[2:]
                saved=path.read_bytes();path.unlink()
                try:
                    self.assertFalse(local_objects(self.project,[self.head],complete_history=True))
                finally:path.write_bytes(saved)

    def test_history_refuses_promisor_grafts_alternates_and_ignores_replacement(self):
        blob=self.git("rev-parse",self.base+":docs/readme.md").decode().strip()
        path=self.repo/".git"/"objects"/blob[:2]/blob[2:]
        saved=path.read_bytes();path.unlink()
        try:
            self.git("config","remote.fixture.promisor","true")
            self.assertFalse(local_objects(self.project,[self.head],complete_history=True))
            self.git("config","--unset","remote.fixture.promisor")
            # A replacement with present bytes cannot hide the missing original.
            present=self.git("rev-parse",self.head+":docs/readme.md").decode().strip()
            self.git("update-ref","refs/replace/"+blob,present)
            self.assertFalse(local_objects(self.project,[self.head],complete_history=True))
            self.git("update-ref","-d","refs/replace/"+blob)
        finally:path.write_bytes(saved)
        for relative,contents in (("info/grafts",self.head+"\n"),
                                  ("objects/info/alternates",str(self.repo/".git"/"objects")+"\n"),
                                  ("objects/pack/fixture.promisor","")):
            with self.subTest(relative=relative):
                special=self.repo/".git"/relative;special.parent.mkdir(exist_ok=True,parents=True)
                special.write_text(contents)
                try:self.assertFalse(local_objects(self.project,[self.head],complete_history=True))
                finally:special.unlink()

    def test_bootstrap_ignores_hostile_config_and_does_not_change_test_git_environment(self):
        source=self.private_source();local=self.indexed();evidence=self.evidence()
        target=self.extract(local,source,evidence)
        global_config=self.root/"hostile.config"
        global_config.write_text("[init]\n templateDir = /does-not-exist\n[core]\n hooksPath = /does-not-exist\n")
        command=local._index_setup(evidence)
        result=subprocess.run(["/bin/sh","-c",command+'git init --quiet child && git init --quiet --bare remote && git -C child -c user.name=Fixture -c user.email=fixture@example.invalid commit --allow-empty --quiet -m fixture && git -C child push ../remote HEAD:refs/heads/main && git -C child fetch ../remote main && test "${GIT_ALLOW_PROTOCOL-unset}" = unset'],
                              cwd=target,env={"PATH":"/usr/bin:/bin","HOME":str(self.root/"empty-home"),
                                             "GIT_CONFIG_GLOBAL":str(global_config)},capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue((target/"child"/".git").is_dir())

    def test_snapshot_changed_after_evidence_is_rejected(self):
        source=self.private_source();evidence=self.evidence()
        (source/"core.py").write_text("different contents\n")
        with patch("kikiops.local_executor.subprocess.Popen") as start:
            result=self.indexed().run(source,self.plan["checks"][0],name="fixture",index=evidence)
        self.assertEqual(result["status"],"blocked");start.assert_not_called()

    def test_metadata_bytes_and_entry_count_are_bounded(self):
        source=self.private_source();evidence=self.evidence();local=self.indexed()
        count=sum(1 for _ in source.rglob("*"))
        with patch("kikiops.local_executor.MAX_SNAPSHOT_FILES",count),tempfile.TemporaryFile(dir=self.root) as stream:
            with self.assertRaises(ValueError):local._archive(source,stream,index=evidence)
        # A source exactly at its byte limit still needs room for index evidence.
        local.plan={**local.plan,"max_snapshot_mb":1}
        large=source/"included.txt";other=sum(p.stat().st_size for p in source.rglob("*") if p.is_file() and p!=large)
        large.write_bytes(b"x"*(1024*1024-other))
        import hashlib
        for row in evidence["entries"]:
            if row[0]=="included.txt":row[2]=hashlib.sha1(b"blob "+str(large.stat().st_size).encode()+b"\0"+large.read_bytes(),usedforsecurity=False).hexdigest()
        with tempfile.TemporaryFile(dir=self.root) as stream:
            with self.assertRaises(ValueError):local._archive(source,stream,index=evidence)

    def test_empty_revision_set_never_certifies_history(self):
        self.assertFalse(local_objects(self.project,[],complete_history=True))


    def committed(self):
        local=self.indexed();local.plan={**local.plan,"git_commit":True}
        return local

    def commit_evidence(self):
        return validation_snapshot.index_evidence(self.project,self.head,include_commit=True)

    def test_commit_policy_is_explicit_and_preserves_existing_plan_identity(self):
        from kikiops.local_validation import digest
        ordinary=validate_plan(self.plan,self.project)
        self.assertFalse(ordinary.get("git_commit",False))
        self.assertEqual(digest(ordinary),digest(validate_plan({**self.plan,"git_commit":False},self.project)))
        self.assertIs(validate_plan({**self.plan,"git_index":True,"git_commit":True},self.project)["git_commit"],True)
        for raw in ({**self.plan,"git_commit":True},*({**self.plan,"git_index":True,"git_commit":v} for v in (1,0,"true",None,[]))):
            with self.subTest(raw=raw),self.assertRaises(ValueError):validate_plan(raw,self.project)

    def test_exact_commit_is_available_but_never_certifies_history(self):
        from dataclasses import replace
        source=self.private_source();evidence=self.commit_evidence();local=self.committed()
        self.assertEqual(evidence["commit"],self.git("cat-file","commit",self.head))
        target=self.extract(local,source,evidence);result=self.setup_index(local,target,evidence)
        self.assertEqual(result.returncode,0,result.stderr)
        def git(*args):return subprocess.run(["git","-C",str(target),*args],capture_output=True,check=True).stdout.strip()
        self.assertEqual(git("rev-parse","--verify","HEAD").decode(),self.head)
        self.assertEqual(git("rev-parse","HEAD^{tree}").decode(),evidence["tree"])
        self.assertEqual(git("cat-file","commit","HEAD"),evidence["commit"].strip())
        self.assertEqual(git("rev-parse","--is-shallow-repository"),b"true")
        self.assertEqual(git("remote"),b"")
        self.assertFalse((target/".kikiops-commit").exists())
        self.assertFalse((target/".git/hooks").exists())
        self.assertTrue((target/".git/kikiops-index-only").is_file())
        self.assertFalse(local_objects(replace(self.project,path=target),[self.head],complete_history=True))
        (target/".git/kikiops-index-only").unlink()
        self.assertFalse(local_objects(replace(self.project,path=target),[self.head],complete_history=True))
        self.assertEqual(self.git("rev-parse","HEAD").decode().strip(),self.head)
        self.assertFalse((source/".git").exists())

    def test_missing_mismatched_or_unapproved_commit_never_starts(self):
        source=self.private_source();evidence=self.commit_evidence()
        variants=[]
        for value in (None,"not bytes",b"",b"x"*65537,evidence["commit"]+b"changed"):
            variants.append((self.committed(),dict(evidence,commit=value)))
        variants += [(self.committed(),self.evidence()),(self.indexed(),evidence)]
        wrong=deepcopy(evidence);wrong["tree"]="a"*40;variants.append((self.committed(),wrong))
        for local,data in variants:
            with self.subTest(data_type=type(data.get("commit"))),patch("kikiops.local_executor.subprocess.Popen") as start:
                result=local.run(source,self.plan["checks"][0],name="fixture",index=data)
                self.assertEqual(result["status"],"blocked");self.assertTrue(result["cleanup_confirmed"]);start.assert_not_called()

    def test_commit_source_path_collision_and_post_archive_tamper_refuse(self):
        source=self.private_source();evidence=self.commit_evidence();local=self.committed()
        for name in (".kikiops-commit",".KIKIOPS-COMMIT"):
            p=source/name;p.write_text("untrusted");p.chmod(0o600)
            try:
                with patch("kikiops.local_executor.subprocess.Popen") as start:
                    result=local.run(source,self.plan["checks"][0],name="fixture",index=evidence)
                self.assertEqual(result["status"],"blocked");start.assert_not_called()
            finally:p.unlink()
        target=self.extract(local,source,evidence)
        (target/".kikiops-commit").write_bytes(evidence["commit"]+b"tampered")
        result=self.setup_index(local,target,evidence)
        self.assertNotEqual(result.returncode,0);self.assertNotIn(b"ready",result.stdout)

    def test_commit_size_is_bounded_before_reading_and_screened(self):
        with patch.object(validation_snapshot,"git_read",wraps=validation_snapshot.git_read) as read:
            with patch.object(validation_snapshot,"MAX_COMMIT_BYTES",len(self.git("cat-file","commit",self.head))-1):
                with self.assertRaises(ValueError):self.commit_evidence()
            self.assertFalse(any(call.args[1][:2]==["cat-file","commit"] for call in read.call_args_list))
        # Deliberately generated scanner fixture, never a real credential.
        self.git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","--allow-empty","-qm",
                 "password = '"+"fixture"*5+"'")
        self.head=self.git("rev-parse","HEAD").decode().strip()
        with self.assertRaisesRegex(ValueError,"Potential credential"):self.commit_evidence()
        evidence=self.evidence();evidence["commit"]=self.git("cat-file","commit",self.head)
        source=self.private_source()
        with patch("kikiops.local_executor.subprocess.Popen") as start:
            result=self.committed().run(source,self.plan["checks"][0],name="fixture",index=evidence)
        self.assertEqual(result["status"],"blocked");start.assert_not_called()

    def test_commit_metadata_counts_toward_size_file_and_storage_limits(self):
        source=self.private_source();local=self.committed();evidence=self.commit_evidence()
        with tempfile.TemporaryFile(dir=self.root) as stream,patch("kikiops.local_executor.storage_preflight") as capacity:
            local._archive(source,stream,index=evidence)
            self.assertLessEqual(os.fstat(stream.fileno()).st_size,capacity.call_args.kwargs["required_bytes"])
            with tarfile.open(fileobj=stream) as archive:
                self.assertEqual(archive.extractfile(".kikiops-commit").read(),evidence["commit"])
        count=sum(1 for _ in source.rglob("*"))
        with patch("kikiops.local_executor.MAX_SNAPSHOT_FILES",count+1),tempfile.TemporaryFile(dir=self.root) as stream:
            with self.assertRaises(ValueError):local._archive(source,stream,index=evidence)
        # Source plus index fits exactly; adding the commit must exceed the limit.
        local.plan={**local.plan,"max_snapshot_mb":1}
        index_size=len(local._index_data(evidence)[1]);large=source/"included.txt"
        other=sum(p.stat().st_size for p in source.rglob("*") if p.is_file() and p!=large)
        large.write_bytes(b"x"*(1024*1024-other-index_size))
        import hashlib
        for row in evidence["entries"]:
            if row[0]=="included.txt":row[2]=hashlib.sha1(b"blob "+str(large.stat().st_size).encode()+b"\0"+large.read_bytes(),usedforsecurity=False).hexdigest()
        with tempfile.TemporaryFile(dir=self.root) as stream:
            with self.assertRaises(ValueError):local._archive(source,stream,index=evidence)
            index_only={k:v for k,v in evidence.items() if k!="commit"}
            local.plan={**local.plan,"git_commit":False}
            local._archive(source,stream,index=index_only)

    def test_commit_environment_identity_changes_only_with_opt_in(self):
        local=self.indexed();identities=[]
        for flag in (None,False,True):
            if flag is not None:local.plan={**local.plan,"git_commit":flag}
            with patch.object(local,"read",side_effect=[self.plan["image_id"]+"|linux|arm64|null",json.dumps(self.engine_metadata())]):
                identities.append(local.fingerprint())
        self.assertEqual(identities[0],identities[1])
        self.assertEqual(identities[2],{**identities[0],"git_commit":True})

    def test_commit_opt_in_separates_cache_and_passes_exact_controller_metadata(self):
        self.run_plan();unchanged=self.run_plan(plan={**self.plan,"git_commit":False})
        self.assertTrue(all(c["cached"] for c in unchanged["checks"]))
        observed=[]
        class CommitExecutor(FakeExecutor):
            def run(executor,source,check,*,name,index):
                observed.append(index)
                return super().run(source,check,name=name)
        self.fake=CommitExecutor(self.calls)
        plan={**self.plan,"git_index":True,"git_commit":True}
        report=self.run_plan(plan=plan)
        self.assertEqual(report["status"],"full_passed")
        self.assertEqual(observed,[self.commit_evidence()]*3)
        self.assertFalse(any(c["cached"] for c in report["checks"]))
        again=self.run_plan(plan=plan)
        self.assertTrue(all(c["cached"] for c in again["checks"]))
        self.assertEqual(len(observed),3)


    LIMITS={"max_objects":1000,"max_pack_mb":8,"max_unpacked_mb":8}

    def history_plan(self,**limits):
        return {**self.plan,"git_index":True,"git_commit":True,"git_history":{**self.LIMITS,**limits}}

    def complete(self,**limits):
        local=self.docker_fixture();local.plan=self.history_plan(**limits)
        return local

    def history(self,name="history.pack",**limits):
        return validation_snapshot.history_evidence(self.project,self.head,self.root/name,{**self.LIMITS,**limits})

    def complete_evidence(self):
        return {**self.commit_evidence(),"history":self.history()}

    def assert_blocked(self,local,source,evidence):
        with patch("kikiops.local_executor.subprocess.Popen") as start:
            result=local.run(source,self.plan["checks"][0],name="fixture",index=evidence)
        self.assertEqual(result["status"],"blocked");self.assertTrue(result["cleanup_confirmed"]);start.assert_not_called()

    def test_history_policy_is_explicit_bounded_and_preserves_existing_identity(self):
        from kikiops.local_validation import digest
        self.assertNotIn("git_history",validate_plan(self.plan,self.project))
        accepted=validate_plan(self.history_plan(),self.project)
        self.assertEqual(accepted["git_history"],self.LIMITS)
        without={k:v for k,v in self.history_plan().items() if k!="git_history"}
        self.assertNotEqual(digest(accepted),digest(validate_plan(without,self.project)))
        invalid=[{**self.history_plan(),"git_history":v} for v in (None,True,False,1,[],{},{"max_objects":1},{**self.LIMITS,"extra":1})]
        invalid+=[self.history_plan(**{k:v}) for k in self.LIMITS for v in (0,-1,True,"1",10**9)]
        invalid+=[{**self.history_plan(),"git_commit":False},{**self.plan,"git_history":self.LIMITS},
                  # Source and pack share the workspace: 32 + 480 leaves no room in 512.
                  self.history_plan(max_pack_mb=480)]
        for raw in invalid:
            with self.subTest(raw=raw.get("git_history")),self.assertRaises(ValueError):validate_plan(raw,self.project)

    def test_complete_history_is_exact_and_contains_only_candidate_objects(self):
        from dataclasses import replace
        self.git("checkout","-q","-b","unrelated")
        (self.repo/"unrelated.txt").write_text("not reachable from the candidate\n")
        self.git("add",".");self.commit("unrelated");other=self.git("rev-parse","HEAD").decode().strip()
        self.git("checkout","-q","main")
        before=self.git("for-each-ref"),self.git("status","--porcelain"),self.git("count-objects","-v")
        source=self.private_source();evidence=self.complete_evidence();local=self.complete()
        self.assertEqual(before,(self.git("for-each-ref"),self.git("status","--porcelain"),self.git("count-objects","-v")))
        target=self.extract(local,source,evidence);result=self.setup_index(local,target,evidence)
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout,b"ready")
        def git(*args,check=True):return subprocess.run(["git","-C",str(target),*args],capture_output=True,check=check)
        self.assertEqual(git("rev-parse","HEAD").stdout.decode().strip(),self.head)
        self.assertEqual(git("rev-parse","--is-shallow-repository").stdout.strip(),b"false")
        self.assertEqual(git("rev-list","HEAD").stdout,self.git("rev-list",self.head))
        # A history scan sees the old content, not only the current tree.
        self.assertIn(b"-old",git("log","-p","--all","--full-history").stdout)
        self.assertEqual(git("status","--porcelain").stdout,b"")
        git("fsck","--full","--strict")
        self.assertNotEqual(git("cat-file","-e",other,check=False).returncode,0)
        self.assertEqual(git("remote").stdout,b"");self.assertFalse((target/".git/hooks").exists())
        self.assertFalse((target/".git/kikiops-index-only").exists())
        self.assertEqual(list(target.glob(".kikiops-*")),[])
        self.assertTrue(local_objects(replace(self.project,path=target),[self.head],complete_history=True))

    def test_incomplete_or_borrowed_history_is_never_packed(self):
        destination=self.root/"history.pack"
        blob=self.git("rev-parse",self.base+":docs/readme.md").decode().strip()
        loose=self.repo/".git/objects"/blob[:2]/blob[2:];saved=loose.read_bytes();loose.unlink()
        try:
            with self.assertRaises(ValueError):self.history()
        finally:loose.write_bytes(saved)
        for relative,contents in (("shallow",self.head+"\n"),("info/grafts",self.head+"\n"),
                                  ("objects/info/alternates",str(self.repo/".git/objects")+"\n"),
                                  ("objects/pack/fixture.promisor",""),("kikiops-index-only",self.head+"\n")):
            special=self.repo/".git"/relative;special.parent.mkdir(parents=True,exist_ok=True);special.write_text(contents)
            try:
                with self.subTest(relative=relative),self.assertRaises(ValueError):self.history()
            finally:special.unlink()
        self.assertFalse(destination.exists())
        self.assertEqual(self.history()["path"],destination)

    def test_index_and_commit_only_repositories_cannot_supply_history(self):
        from dataclasses import replace
        source=self.private_source();evidence=self.commit_evidence();local=self.committed()
        target=self.extract(local,source,evidence)
        self.assertEqual(self.setup_index(local,target,evidence).returncode,0)
        with self.assertRaises(ValueError):
            validation_snapshot.history_evidence(replace(self.project,path=target),self.head,self.root/"refused.pack",self.LIMITS)
        self.assertFalse((self.root/"refused.pack").exists())

    def test_history_limits_refuse_one_over_and_accept_the_boundary(self):
        exact=self.history();count,size=exact["objects"],exact["unpacked_bytes"]
        self.assertEqual(self.history("exact.pack",max_objects=count)["objects"],count)
        from kikiops.correction import GitCleanupUnconfirmed
        # An ordinary refusal must not be mistaken for a surviving process, even
        # when Git exits before the bound is enforced. Repeat to cover that race.
        for _ in range(5):
            with self.assertRaisesRegex(ValueError,"output bound|exceeds bounds") as refused:
                self.history("count.pack",max_objects=count-1)
            self.assertNotIsInstance(refused.exception,GitCleanupUnconfirmed)
        self.assertFalse((self.root/"count.pack").exists())
        with self.assertRaises(ValueError):self.run_plan(plan=self.history_plan(max_objects=count-1))
        self.assertFalse((self.state/"validation/active.json").exists())
        self.assertEqual(self.run_plan()["status"],"full_passed")
        self.assertLess(size,1024*1024)
        # Incompressible, and large enough that Git is still writing at the bound.
        (self.repo/"large.bin").write_bytes(os.urandom(6*1024*1024));self.git("add",".");self.commit("large")
        self.head=self.git("rev-parse","HEAD").decode().strip()
        with self.assertRaisesRegex(ValueError,"byte limit"):self.history("unpacked.pack",max_unpacked_mb=1)
        self.assertFalse((self.root/"unpacked.pack").exists())
        with self.assertRaisesRegex(ValueError,"output bound"):self.history("packed.pack",max_pack_mb=1)

    def test_history_storage_is_checked_before_any_pack_is_written(self):
        from types import SimpleNamespace
        from kikiops.host_security import STORAGE_RESERVE_BYTES
        with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=STORAGE_RESERVE_BYTES+4096)):
            with self.assertRaisesRegex(ValueError,"storage"):self.history()
        self.assertFalse((self.root/"history.pack").exists())
        source=self.private_source();evidence=self.complete_evidence();local=self.complete()
        with tempfile.TemporaryFile(dir=self.root) as stream,patch("kikiops.local_executor.storage_preflight") as capacity:
            local._archive(source,stream,index=evidence)
            required=capacity.call_args.kwargs["required_bytes"]
            self.assertGreater(required,evidence["history"]["pack_bytes"])
            self.assertLessEqual(os.fstat(stream.fileno()).st_size,required)

    def test_missing_unapproved_or_malformed_history_never_starts(self):
        source=self.private_source();evidence=self.complete_evidence();history=evidence["history"]
        self.assert_blocked(self.complete(),source,self.commit_evidence())
        self.assert_blocked(self.committed(),source,evidence)
        changes=[None,{},{k:v for k,v in history.items() if k!="objects"},{**history,"extra":1}]
        changes+=[{**history,k:v} for k,v in (("path",str(history["path"])),("objects",0),("objects",True),("objects",1001),
                  ("objects",history["objects"]+1),("unpacked_bytes",9*1024*1024),("pack_bytes",history["pack_bytes"]-1),
                  ("pack_bytes",9*1024*1024),("pack_sha256","a"*64),("pack_checksum","x"*40),
                  ("pack_checksum","a"*40+"; true"),("inventory_digest",None))]
        for change in changes:
            with self.subTest(change=change):self.assert_blocked(self.complete(),source,{**evidence,"history":change})

    def test_tampered_replaced_or_exposed_pack_never_starts(self):
        source=self.private_source();evidence=self.complete_evidence();pack=evidence["history"]["path"];good=pack.read_bytes()
        flipped=bytearray(good);flipped[len(good)//2]^=1
        for contents in (bytes(flipped),good+b"x",good[:-1],b""):
            pack.write_bytes(contents)
            with self.subTest(size=len(contents)):self.assert_blocked(self.complete(),source,evidence)
        pack.write_bytes(good);pack.chmod(0o644);self.assert_blocked(self.complete(),source,evidence)
        pack.chmod(0o600);link=self.root/"second-link";os.link(pack,link)
        self.assert_blocked(self.complete(),source,evidence);link.unlink()
        moved=self.root/"moved.pack";pack.rename(moved);pack.symlink_to(moved)
        self.assert_blocked(self.complete(),source,evidence);pack.unlink()
        self.assert_blocked(self.complete(),source,evidence)

    def test_history_source_path_collision_refuses(self):
        source=self.private_source();evidence=self.complete_evidence()
        for name in (".kikiops-history.pack",".KIKIOPS-HISTORY.PACK"):
            path=source/name;path.write_text("untrusted");path.chmod(0o600)
            try:
                with self.subTest(name=name):self.assert_blocked(self.complete(),source,evidence)
            finally:path.unlink()

    def test_sandbox_import_failures_are_blocked_before_the_check(self):
        import shutil
        source=self.private_source();evidence=self.complete_evidence();local=self.complete()
        pristine=self.extract(local,source,evidence)
        def attempt(evidence,mutate=lambda target:None):
            target=self.root/"attempt"
            shutil.copytree(pristine,target)
            try:
                mutate(target);result=self.setup_index(local,target,evidence)
                self.assertEqual(result.returncode,125);self.assertNotIn(b"ready",result.stdout)
            finally:shutil.rmtree(target)
        def corrupt(target):
            path=target/".kikiops-history.pack";data=bytearray(path.read_bytes());data[len(data)//2]^=1;path.write_bytes(data)
        def forge(target):
            # A self-consistent pack of a different, incomplete object set.
            oids=self.git("rev-list","--objects","--no-object-names",self.head).splitlines()
            packed=subprocess.run(["git","-C",str(self.repo),"pack-objects","--stdout"],input=b"\n".join(oids[:-1])+b"\n",
                                  capture_output=True,check=True).stdout
            (target/".kikiops-history.pack").write_bytes(packed);return packed[-20:].hex()
        attempt(evidence,corrupt)
        attempt(evidence,lambda t:(t/".kikiops-history.pack").unlink())
        attempt(evidence,lambda t:(t/".kikiops-commit").write_bytes(evidence["commit"]+b"x"))
        attempt(evidence,lambda t:(t/".git").mkdir())
        attempt({**evidence,"history":{**evidence["history"],"objects":evidence["history"]["objects"]+1}})
        scratch=self.root/"forged";scratch.mkdir();checksum=forge(scratch)
        attempt({**evidence,"history":{**evidence["history"],"pack_checksum":checksum,"objects":evidence["history"]["objects"]-1}},forge)
        self.assertEqual(self.setup_index(local,pristine,evidence).stdout,b"ready")

    def test_history_environment_identity_changes_only_with_opt_in(self):
        identities=[]
        for local in (self.committed(),self.complete(),self.complete(max_objects=999)):
            with patch.object(local,"read",side_effect=[self.plan["image_id"]+"|linux|arm64|null",json.dumps(self.engine_metadata())]):
                identities.append(local.fingerprint())
        self.assertNotIn("git_history",identities[0])
        self.assertEqual(identities[1],{**identities[0],"git_history":self.LIMITS})
        self.assertNotEqual(identities[1],identities[2])

    def history_executor(self,observed):
        class HistoryExecutor(FakeExecutor):
            def run(executor,source,check,*,name,index):
                history=index["history"];observed.append((history["path"],history["path"].stat().st_size))
                return super().run(source,check,name=name)
        return HistoryExecutor(self.calls)

    def test_history_is_prepared_once_recorded_cached_and_removed(self):
        observed=[];self.fake=self.history_executor(observed)
        with patch("kikiops.local_validation.history_evidence",wraps=validation_snapshot.history_evidence) as prepare:
            report=self.run_plan(plan=self.history_plan())
            self.assertEqual(report["status"],"full_passed");self.assertEqual(prepare.call_count,1)
            again=self.run_plan(plan=self.history_plan())
            self.assertTrue(all(c["cached"] for c in again["checks"]));self.assertEqual(prepare.call_count,1)
        self.assertEqual(len(observed),3);self.assertEqual(len(set(observed)),1);self.assertFalse(observed[0][0].exists())
        folder=self.state/"validation"
        receipt=json.loads((folder/(report["checks"][0]["receipt"]+".json")).read_text())
        self.assertEqual(set(receipt["history"]),set(validation_snapshot.HISTORY_SUMMARY))
        self.assertEqual(receipt["history"]["pack_bytes"],observed[0][1])
        self.assertFalse((folder/"active.json").exists());self.assertEqual(list(folder.glob("validation-*/")),[])

    def test_refused_history_starts_no_check_and_leaves_no_marker(self):
        observed=[];self.fake=self.history_executor(observed)
        with self.assertRaises(ValueError):self.run_plan(plan=self.history_plan(max_objects=1))
        folder=self.state/"validation"
        self.assertEqual(observed,[]);self.assertFalse((folder/"active.json").exists())
        self.assertEqual(list(folder.glob("*.json")),[]);self.assertEqual(list(folder.glob("validation-*/")),[])

    def test_unconfirmed_git_cleanup_blocks_later_runs(self):
        from kikiops.correction import GitCleanupUnconfirmed
        observed=[];self.fake=self.history_executor(observed)
        with patch("kikiops.correction._inventory",side_effect=GitCleanupUnconfirmed("fixture")),self.assertRaises(GitCleanupUnconfirmed):
            self.run_plan(plan=self.history_plan())
        self.assertTrue((self.state/"validation/active.json").is_file())
        with self.assertRaisesRegex(ValueError,"unconfirmed"):self.run_plan(plan=self.history_plan())
        self.assertEqual(observed,[])

    def test_killed_controller_blocks_until_reconciled_then_discards_only_its_workspace(self):
        import signal
        import sys
        script=("import json,os,signal,sys\nfrom pathlib import Path\nfrom kikiops import local_validation as v\n"
                "from kikiops.config import Project,ROLES\n"
                "class E:\n def fingerprint(self):return {}\n"
                "real=v.history_evidence\n"
                "def killed(*a):\n real(*a);os.kill(os.getpid(),signal.SIGKILL)\n"
                "v.history_evidence=killed\n"
                "repo,state,plan,head=sys.argv[1:]\n"
                "v.run_local(Project('sample',Path(repo),'example/example','main',ROLES),Path(state),json.loads(plan),head,"
                "execute=True,executor_factory=lambda *a:E())\n")
        child=subprocess.run([sys.executable,"-c",script,str(self.repo),str(self.state),json.dumps(self.history_plan()),self.head],
                             cwd=Path(__file__).resolve().parent.parent,capture_output=True,timeout=60)
        self.assertEqual(child.returncode,-signal.SIGKILL,child.stderr)
        folder=self.state/"validation";stale=list(folder.glob("validation-*/"))
        self.assertEqual(len(stale),1);self.assertTrue((stale[0]/"history.pack").is_file())
        observed=[];self.fake=self.history_executor(observed)
        with self.assertRaisesRegex(ValueError,"unconfirmed"):self.run_plan(plan=self.history_plan())
        self.assertTrue(stale[0].is_dir());self.assertEqual(observed,[])
        # Operator inspection is simulated by removing the marker.
        (folder/"active.json").unlink()
        import shutil
        # Same name shape without a claim, and a renamed copy of a real workspace.
        saved=folder/"validation-receipts";saved.mkdir(mode=0o700);(saved/"keep").write_text("keep")
        copied=folder/"validation-evidence";shutil.copytree(stale[0],copied)
        self.run_plan(plan=self.history_plan(),execute=False,evidence_only=True);self.assertTrue(stale[0].is_dir())
        ordinary=self.fake;self.fake=FakeExecutor(self.calls)
        self.assertEqual(self.run_plan()["status"],"full_passed");self.assertTrue(stale[0].is_dir())
        self.fake=ordinary
        self.assertEqual(self.run_plan(plan=self.history_plan())["status"],"full_passed")
        self.assertFalse(stale[0].exists());self.assertTrue((saved/"keep").is_file())
        self.assertTrue((copied/"history.pack").is_file())

    def test_stale_cleanup_follows_no_links_hides_paths_and_keeps_its_own_workspace(self):
        from kikiops import local_validation
        observed=[];self.fake=self.history_executor(observed);self.run_plan(plan=self.history_plan())
        folder=self.state/"validation"
        def claimed(path,name):
            path.mkdir(mode=0o700);claim=path/local_validation.WORKSPACE_CLAIM
            claim.write_bytes(local_validation.workspace_claim(name));claim.chmod(0o600);(path/"private-name").write_text("keep")
        outside=self.root/"outside";claimed(outside,"validation-abcdefgh")
        link=folder/"validation-abcdefgh";link.symlink_to(outside)
        # An unnormalized caller path must not make the run delete itself.
        current=folder/"validation-current1";claimed(current,current.name)
        local_validation.discard_stale_runs(self.state/".."/self.state.name/"validation",current)
        self.assertTrue(link.is_symlink());self.assertTrue((outside/"private-name").is_file());self.assertTrue(current.is_dir())
        (current/"source").mkdir()
        with patch("kikiops.local_validation.shutil.rmtree",side_effect=PermissionError(13,"denied","private-name")):
            with self.assertRaisesRegex(ValueError,"could not be removed") as error:
                local_validation.discard_stale_runs(folder,folder/"other")
        self.assertNotIn("private-name",str(error.exception))
        # The claim survives a partial removal, so the next run finishes it.
        self.assertTrue((current/"source").is_dir())
        local_validation.discard_stale_runs(folder,folder/"other");self.assertFalse(current.exists())

    def test_git_group_is_confirmed_only_when_gone_after_reaping(self):
        import signal
        from kikiops import correction
        kill=os.killpg
        for persistent in (False,True):
            calls=[];refusals=float("inf") if persistent else 3
            def refuse(group,number):
                calls.append(group)
                if len(calls)==1:kill(group,signal.SIGKILL)
                if len(calls)<=refusals:raise PermissionError
                return kill(group,number)
            with self.subTest(persistent=persistent),patch.object(correction.os,"killpg",side_effect=refuse), \
                    patch.object(correction,"GROUP_EXIT_SECONDS",.1 if persistent else 5):
                with self.assertRaises(ValueError) as error:correction._git(self.repo,"rev-parse","HEAD",limit=1)
                self.assertIs(isinstance(error.exception,correction.GitCleanupUnconfirmed),persistent)
                self.assertGreater(len(calls),3)

    def test_second_interrupt_during_git_cleanup_keeps_the_marker(self):
        from kikiops import correction
        wait=subprocess.Popen.wait
        for stage in ("wait","poll"):
            state=[]
            def interrupted(process,timeout=None):
                result=wait(process,timeout);raise KeyboardInterrupt
            def refuse(group,number):
                state.append(group)
                if len(state)>1:raise KeyboardInterrupt
                raise PermissionError
            broken=patch.object(correction.subprocess.Popen,"wait",interrupted) if stage=="wait" else patch.object(correction.os,"killpg",side_effect=refuse)
            with self.subTest(stage=stage),broken,self.assertRaises(correction.GitCleanupUnconfirmed):
                correction._git(self.repo,"rev-parse","HEAD",limit=1)

    def test_whole_container_script_preserves_check_exit_and_blocks_failed_import(self):
        import shutil
        source=self.private_source();evidence=self.complete_evidence();local=self.complete()
        tar=shutil.which("tar",path="/bin:/usr/bin")
        def execute(evidence,code,*,corrupt=False):
            check={**self.plan["checks"][0],"argv":["/bin/sh","-c","printf started; exit "+str(code)]}
            command=local.command("fixture",source,check,index=evidence);script=command.index("-c",command.index(self.plan["image_id"]))+1
            # Container limits and mounts are checked elsewhere; keep the rest exactly.
            shell=command[script];shell=shell[shell.index("umask 077;"):].replace("/bin/tar",tar)
            with tempfile.TemporaryDirectory(dir=self.root) as work,tempfile.TemporaryFile(dir=self.root) as stream:
                local._archive(source,stream,index=evidence)
                if corrupt:stream.truncate(1024);stream.seek(0)
                result=subprocess.run(["/bin/sh","-c",shell,*command[script+1:]],cwd=work,stdin=stream,capture_output=True)
            return result.returncode,result.stdout
        for code in (0,1,3):self.assertEqual(execute(evidence,code),(code,b"started"))
        self.assertEqual(execute(evidence,0,corrupt=True),(125,b""))


# Inherited methods are fixtures only; contract cases in this file run once.
for _name in dir(fixtures.LocalValidationTest):
    if _name.startswith("test_") and _name not in IndexValidationTest.__dict__:
        setattr(IndexValidationTest,_name,None)

if __name__=="__main__":unittest.main()
