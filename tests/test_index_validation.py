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


# Inherited methods are fixtures only; contract cases in this file run once.
for _name in dir(fixtures.LocalValidationTest):
    if _name.startswith("test_") and _name not in IndexValidationTest.__dict__:
        setattr(IndexValidationTest,_name,None)

if __name__=="__main__":unittest.main()
