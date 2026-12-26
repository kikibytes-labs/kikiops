"""Correction preparation contracts using real local Git and controller records."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from kikiops import proposal, correction
from kikiops.config import Config, Project, ROLES
from kikiops.defects import approval
from kikiops.store import Queue


class CorrectionCandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.originals = {"core.py": "value = 1\n", "test_core.py": "assert True\n"}
        for name, value in self.originals.items():
            (self.repo / name).write_text(value)
        (self.repo / "untouched.txt").write_text("preserved\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Base")
        self.base = self.git("rev-parse", "HEAD")
        self.q = Queue(self.root / "state")
        self.addCleanup(self.q.close)
        self.project = Project("fixture", self.repo, "example/example", "main", ROLES,
                               defect_policy="evidence_backed_proposals")
        self.cfg = Config(self.q.state, {"fixture": self.project}, 10, 60, 60, False)
        context = {"evidence_type": "reproduced", "expected": "Fixture value is two",
                   "observed": "Fixture value is one", "contract_basis": "Synthetic fixture contract",
                   "reproduction": "Read fixture value", "regression_validation": "Assert the exact value"}
        approved = approval("fixture", "correctness", self.base, list(self.originals), context)
        self.author, _ = self.q.enqueue("fixture", "correctness", "author", "P1", "Fixture correction",
            {"kind": "defect_proposal", "head": self.base, "paths": sorted(self.originals), "defect": approved})
        task = self.q.claim(3)
        self.q.record_provider(task, "codex")
        self.replacements = {"core.py": "value = 2\n", "test_core.py": "from core import value\nassert value == 2\n"}
        data = proposal.build_patch(self.originals, {"summary": "Fixture correction", "evidence": [], "changes": [
            {"path": name, "original_sha256": proposal.digest(self.originals[name].encode()), "replacement": value}
            for name, value in self.replacements.items()]})
        self.manifest = proposal.persist(self.q.state, task, self.base, list(self.originals), data, self.originals, defect=approved)
        report = {"summary": "Fixture", "risk": "UNKNOWN", "status": "waiting_owner", "findings": [],
                  "evidence": [], "next_step": "Independent review"}
        self.q.finish_proposal(self.author, report, self.manifest)
        reviewer = self.q.claim(3)
        self.reviewer = reviewer["id"]
        self.q.record_provider(reviewer, "codex")
        self.q.finish(self.reviewer, "complete", {**report, "risk": "LOW", "status": "complete", "next_step": "Candidate trial"})

    def git(self, *args, cwd=None, data=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], input=data,
                              capture_output=True, check=True).stdout.decode().strip()

    def prepare(self, **kwargs):
        from kikiops.correction import prepare_candidates
        return prepare_candidates(self.q, self.cfg, self.project, self.author, ["test_core.py"], **kwargs)

    def execute(self):
        plan = self.prepare()
        return self.prepare(execute=True, approved_digest=plan["plan_digest"])

    def test_preview_requires_separate_execution_and_does_not_prepare_objects(self):
        result = self.prepare()
        self.assertFalse((self.q.state / "corrections").exists())
        self.assertNotEqual(result["plan"]["author_execution"], result["plan"]["review_execution"])
        self.q.db.execute("DELETE FROM executions WHERE task_id=?", (self.reviewer,))
        with self.assertRaises(ValueError):
            self.prepare()

    def test_exact_sibling_commits_keep_regressions_identical_and_checkout_untouched(self):
        (self.repo / "core.py").write_text("Owner's uncommitted work\n")
        before = self.git("status", "--porcelain")
        usage = self.q.usage_count()
        result = self.execute()
        store = Path(result["path"])
        for name in ("regression_candidate", "correction_candidate"):
            self.assertEqual(self.git("show", "-s", "--format=%P", result[name], cwd=store), self.base)
        red, green = result["regression_candidate"], result["correction_candidate"]
        self.assertEqual(self.git("show", red + ":core.py", cwd=store), "value = 1")
        self.assertEqual(self.git("show", green + ":core.py", cwd=store), "value = 2")
        self.assertEqual(self.git("rev-parse", red + ":test_core.py", cwd=store),
                         self.git("rev-parse", green + ":test_core.py", cwd=store))
        self.assertEqual(self.git("diff", "--name-only", self.base, red, cwd=store), "test_core.py")
        self.assertEqual(self.git("diff", "--name-only", self.base, green, cwd=store).splitlines(), ["core.py", "test_core.py"])
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.q.usage_count(), usage)
        self.assertFalse(result["tests_executed"])
        self.assertFalse(result["publication_authorized"])
        self.assertFalse((store / "objects/info/alternates").exists())
        self.assertEqual(self.git("remote", cwd=store), "")
        self.git("fsck", "--full", "--strict", "--no-dangling", red, green, cwd=store)
        self.assertEqual(self.execute(), result)

    def test_explicit_digest_required_and_changed_base_or_policy_refuses(self):
        plan = self.prepare()
        for approved in (None, "f" * 64):
            with self.assertRaises(ValueError):
                self.prepare(execute=True, approved_digest=approved)
        self.project = replace(self.project, defect_policy="behavior_preserving")
        with self.assertRaises(ValueError):
            self.prepare(execute=True, approved_digest=plan["plan_digest"])
        self.project = self.cfg.projects["fixture"]
        self.git("commit", "--allow-empty", "-qm", "Owner advance")
        with self.assertRaises(ValueError):
            self.prepare(execute=True, approved_digest=plan["plan_digest"])

    def test_nonempty_distinct_regression_and_correction_are_required(self):
        from kikiops.correction import prepare_candidates
        for paths in ([], ["unknown.py"], ["core.py", "test_core.py"], ["test_core.py", "test_core.py"]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                prepare_candidates(self.q, self.cfg, self.project, self.author, paths)

    def test_bound_reachable_history_before_pack_and_preserve_unrelated_state(self):
        # An inaccessible ancestor blob must not be hidden by a valid current tree.
        base_blob = self.git("rev-parse", self.base + ":untouched.txt")
        blob = self.repo / ".git/objects" / base_blob[:2] / base_blob[2:]
        blob.unlink()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.q.state / "corrections").exists())

    def test_unrelated_ready_work_remains_claimable_after_preparation(self):
        self.execute()
        other, _ = self.q.enqueue("fixture", "performance", "independent", "P1", "Independent", {"kind": "manual"})
        self.assertEqual(self.q.claim(3)["id"], other)

    def test_storage_refusal_and_interrupted_preparation_never_replay(self):
        plan = self.prepare()
        from kikiops import correction
        with patch.object(correction, "storage_preflight", side_effect=ValueError("storage unavailable")):
            with self.assertRaises(ValueError):
                self.prepare(execute=True, approved_digest=plan["plan_digest"])
        # Capacity refusal occurs before a durable operation is claimed.
        with patch.object(correction, "_import_base", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.prepare(execute=True, approved_digest=plan["plan_digest"])
        with patch.object(correction, "_import_base", side_effect=AssertionError("must not retry")):
            with self.assertRaisesRegex(ValueError, "interrupted|incomplete|inspection"):
                self.prepare(execute=True, approved_digest=plan["plan_digest"])

    def test_cli_preview_and_explicit_execution_preserve_separate_authority(self):
        from kikiops.cli import main
        args = ["prepare-correction", "fixture", str(self.author), "--regression-file", "test_core.py"]
        with patch("kikiops.cli.load", return_value=self.cfg):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(args), 0)
            preview = json.loads(output.getvalue())
            self.assertFalse((self.q.state / "corrections").exists())
            with redirect_stderr(io.StringIO()):
                self.assertEqual(main(args + ["--execute"]), 1)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(args + ["--execute", "--approve-digest", preview["plan_digest"]]), 0)
            receipt = json.loads(output.getvalue())
            self.assertFalse(receipt["tests_executed"])
            self.assertFalse(receipt["publication_authorized"])
            self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_prepared_object_corruption_never_reuses_completion(self):
        result = self.execute()
        store = Path(result["path"])
        oid = result["correction_candidate"]
        commit = store / "objects" / oid[:2] / oid[2:]
        commit.chmod(0o600)
        commit.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            self.execute()


class CorrectionIsolationTests(unittest.TestCase):
    setUp=CorrectionCandidateTests.setUp
    git=CorrectionCandidateTests.git
    prepare=CorrectionCandidateTests.prepare
    execute=CorrectionCandidateTests.execute

    def test_closed_object_limit_range(self):
        for value in (0,-1,3073,True,1.5,'1'):
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.prepare(max_object_mb=value)

    def test_reachable_deleted_ancestor_blob_is_in_unpacked_budget(self):
        path=self.repo/'historical.txt';path.write_bytes(b'x'*(1024*1024+1))
        self.git('add','historical.txt');self.git('commit','-qm','Large ancestor')
        self.git('rm','historical.txt');self.git('commit','-qm','Delete from current tree')
        head=self.git('rev-parse','HEAD')
        with self.assertRaisesRegex(ValueError,'unpacked byte limit'):
            correction._inventory(self.repo,head,1024*1024)
        self.assertFalse((self.q.state/'corrections').exists())

    def test_source_configuration_never_reaches_prepared_store_or_executes(self):
        hooks=self.root/'hooks';hooks.mkdir();marker=self.root/'executed'
        for name in ('pre-commit','post-commit','post-checkout'):
            hook=hooks/name;hook.write_text('#!/bin/sh\ntouch '+str(marker)+'\n');hook.chmod(0o700)
        self.git('config','core.hooksPath',str(hooks))
        self.git('remote','add','origin','https://invalid.example/no-access.git')
        result=self.execute();store=Path(result['path'])
        self.assertFalse(marker.exists())
        self.assertEqual((store/'config').read_bytes(),correction.STORE_CONFIG)
        self.assertEqual(self.git('remote',cwd=store),'')
        self.assertFalse((store/'hooks').exists())

    def test_alternate_or_graft_sources_are_refused(self):
        for name in ('objects/info/alternates','info/grafts','kikiops-index-only'):
            path=self.repo/'.git'/name;path.parent.mkdir(exist_ok=True,parents=True);path.write_text('')
            with self.subTest(name=name),self.assertRaises(ValueError):self.prepare()
            path.unlink()
        self.assertFalse((self.q.state/'corrections').exists())

    def test_changed_author_and_reviewer_result_provenance_refuses(self):
        for task in (self.author,self.reviewer):
            saved=self.q.db.execute('SELECT result FROM tasks WHERE id=?',(task,)).fetchone()[0]
            changed=json.loads(saved);changed['summary']='Changed after execution'
            self.q.db.execute('UPDATE tasks SET result=? WHERE id=?',(json.dumps(changed),task))
            with self.subTest(task=task),self.assertRaises(ValueError):self.prepare()
            self.q.db.execute('UPDATE tasks SET result=? WHERE id=?',(saved,task))
        self.assertFalse((self.q.state/'corrections').exists())

    def test_fake_completed_path_refuses_without_following_it(self):
        result=self.execute();operation=Path(result['path']).parent
        receipt=operation/'receipt.json';value=json.loads(receipt.read_bytes())
        value['path']=str(self.repo);receipt.write_text(json.dumps(value))
        before=self.git('status','--porcelain')
        with self.assertRaises(ValueError):self.execute()
        self.assertEqual(self.git('status','--porcelain'),before)

    def test_extra_refs_are_not_completion(self):
        result=self.execute();store=Path(result['path'])
        self.git('update-ref','refs/heads/foreign',self.base,cwd=store)
        with self.assertRaisesRegex(ValueError,'refs changed|unauthorized'):self.execute()

    def test_extra_unreachable_object_is_not_exact_prepared_graph(self):
        result=self.execute();store=Path(result['path'])
        self.git('hash-object','-w','--stdin',data=b'foreign\n',cwd=store)
        with self.assertRaisesRegex(ValueError,'object inventory'):self.execute()

    def inspected(self,result):
        """How often one inspection reads the whole copy again."""
        real=correction._git;reads=[]
        def git(root,*args,**options):
            if args[0]=='fsck':reads.append(root)
            return real(root,*args,**options)
        with patch.object(correction,'_git',side_effect=git):
            correction.inspect_candidates(self.q,self.cfg,self.project,self.author,['test_core.py'],Path(result['path']).parent.name)
        return len(reads)

    def test_an_unchanged_copy_is_read_in_full_only_once(self):
        result=self.execute()
        # So soon after the last write, a file's times prove nothing.
        with patch.object(correction,'SETTLED_SECONDS',3600):self.assertEqual([self.inspected(result) for _ in range(2)],[1,1])
        with patch.object(correction,'SETTLED_SECONDS',0):self.assertEqual([self.inspected(result) for _ in range(3)],[1,0,0])

    def test_any_change_to_a_remembered_copy_is_found(self):
        import os
        oid=lambda r:r['correction_candidate'];blob=lambda r:Path(r['path'])/'objects'/oid(r)[:2]/oid(r)[2:]
        def rewrite(r):
            path=blob(r);info=path.stat();data=bytearray(path.read_bytes());data[-1]^=1;path.chmod(0o600);path.write_bytes(data);path.chmod(info.st_mode);os.utime(path,ns=(info.st_atime_ns,info.st_mtime_ns))
        def replace_file(r):path=blob(r);data=path.read_bytes();path.unlink();path.write_bytes(data[:-1]+b'x');path.chmod(0o600)
        def extra(r):self.git('hash-object','-w','--stdin',data=b'foreign\n',cwd=Path(r['path']))
        def ref(r):self.git('update-ref','refs/heads/foreign',self.base,cwd=Path(r['path']))
        for change in (rewrite,replace_file,extra,ref):
            with self.subTest(change=change.__name__),patch.object(correction,'SETTLED_SECONDS',0):
                self.setUp();result=self.execute();self.assertEqual([self.inspected(result) for _ in range(2)],[1,0]);change(result)
                with self.assertRaises(ValueError):self.inspected(result)

    def test_a_remembered_copy_never_outlives_its_approval(self):
        with patch.object(correction,'SETTLED_SECONDS',0):
            result=self.execute();self.assertEqual([self.inspected(result) for _ in range(2)],[1,0])
            for bad in ('0'*64,'../x',None):
                with self.subTest(bad=bad),self.assertRaises(ValueError):correction.inspect_candidates(self.q,self.cfg,self.project,self.author,['test_core.py'],bad)
            self.q.db.execute("DELETE FROM executions WHERE task_id=?",(self.reviewer,))
            with self.assertRaises(ValueError):self.inspected(result)

    def test_hardlinked_or_redirected_store_refuses(self):
        result=self.execute();store=Path(result['path'])
        (store/'foreign').symlink_to(self.repo)
        with self.assertRaises(ValueError):self.execute()

    def test_concurrent_claim_is_rejected_before_import(self):
        plan=self.prepare();original=correction._import_base;attempted=[]
        def overlap(*args):
            with self.assertRaisesRegex(ValueError,'already in progress'):
                self.prepare(execute=True,approved_digest=plan['plan_digest'])
            attempted.append(True)
            return original(*args)
        with patch.object(correction,'_import_base',side_effect=overlap):
            result=self.prepare(execute=True,approved_digest=plan['plan_digest'])
        self.assertTrue(result['regression_candidate']);self.assertEqual(attempted,[True])

    def test_hardlinked_object_refuses_completed_replay(self):
        import os
        result=self.execute();store=Path(result['path']);oid=result['correction_candidate']
        os.link(store/'objects'/oid[:2]/oid[2:],self.root/'borrowed-object')
        with self.assertRaisesRegex(ValueError,'borrowed|redirected'):self.execute()

    def test_validly_encoded_wrong_source_blob_cannot_complete(self):
        import zlib
        plan=self.prepare();oid=self.git('rev-parse',self.base+':untouched.txt')
        blob=self.repo/'.git/objects'/oid[:2]/oid[2:];blob.chmod(0o600)
        blob.write_bytes(zlib.compress(b'blob 10\0incorrect\n'))
        with self.assertRaises(ValueError):self.prepare(execute=True,approved_digest=plan['plan_digest'])
        self.assertFalse(list((self.q.state/'corrections').glob('*/receipt.json')))

    def test_timeout_kills_live_git_group(self):
        import os
        import tempfile
        oid=self.git('hash-object','-w','--stdin',data=os.urandom(4*1024*1024))
        original=correction.os.killpg;groups=[]
        def observe(group,sig):
            groups.append(group)
            return original(group,sig)
        with tempfile.TemporaryFile() as output,patch.object(correction,'GIT_SECONDS',0.001), \
                patch.object(correction.os,'killpg',side_effect=observe), \
                self.assertRaisesRegex(ValueError,'timed out'):
            correction._git(self.repo,'pack-objects','--stdout','--no-reuse-object','--window=0',
                            '--threads=1',data=(oid+'\n').encode(),output=output,limit=8*1024*1024)
        self.assertEqual(len(groups),1)
        with self.assertRaises(ProcessLookupError):os.getpgid(groups[0])

    def test_pack_output_is_bounded_even_when_process_keeps_writing(self):
        # Keep the real Git producer alive long enough to exercise group cleanup.
        # Tiny packs may finish before signal delivery on macOS.
        import os
        import tempfile
        oid=self.git('hash-object','-w','--stdin',data=os.urandom(4*1024*1024))
        with tempfile.TemporaryFile() as output,self.assertRaisesRegex(ValueError,'output bound'):
            correction._git(self.repo,'pack-objects','--stdout','--no-reuse-object','--window=0',
                            '--threads=1',data=(oid+'\n').encode(),output=output,limit=1)


    def test_single_pack_is_indexed_in_place_and_renamed_without_duplicate(self):
        original=correction._git;observed=[]
        def inspect(root,*args,**kwargs):
            if args[0]=='index-pack':
                self.assertNotIn('--stdin',args)
                staged=Path(args[-1]);self.assertEqual(staged.suffix,'.pack')
                self.assertEqual(list(staged.parent.rglob('*.pack')),[staged])
                observed.append((staged.stat().st_dev,staged.stat().st_ino,staged.stat().st_size))
            return original(root,*args,**kwargs)
        with patch.object(correction,'_git',side_effect=inspect):result=self.execute()
        packs=list(Path(result['path']).parent.rglob('*.pack'))
        self.assertEqual(len(packs),1)
        self.assertEqual(observed,[(packs[0].stat().st_dev,packs[0].stat().st_ino,packs[0].stat().st_size)])
        self.assertFalse((packs[0].parent.parent.parent.parent/'base.pack').exists())

    def test_interrupted_index_keeps_one_staging_pack_and_blocks_replay(self):
        original=correction._git;staged=[]
        def interrupt(root,*args,**kwargs):
            if args[0]=='index-pack':
                self.assertNotIn('--stdin',args)
                staged.append(Path(args[-1]))
                raise KeyboardInterrupt
            return original(root,*args,**kwargs)
        with patch.object(correction,'_git',side_effect=interrupt),self.assertRaises(KeyboardInterrupt):self.execute()
        self.assertEqual(len(staged),1);self.assertTrue(staged[0].is_file())
        self.assertTrue((staged[0].parent/'intent.json').is_file())
        self.assertFalse((staged[0].parent/'receipt.json').exists())
        with patch.object(correction,'_import_base',side_effect=AssertionError('must not import again')), \
                self.assertRaisesRegex(ValueError,'Interrupted|incomplete|inspection'):self.execute()

    def test_corrupt_staging_pack_cannot_complete_or_retry(self):
        original=correction._git;attempts=[]
        def corrupt(root,*args,**kwargs):
            if args[0]=='index-pack':
                self.assertNotIn('--stdin',args)
                staged=Path(args[-1]);data=bytearray(staged.read_bytes());data[-1]^=1
                staged.write_bytes(data);attempts.append(staged)
            return original(root,*args,**kwargs)
        with patch.object(correction,'_git',side_effect=corrupt),self.assertRaises(ValueError):self.execute()
        self.assertEqual(len(attempts),1)
        self.assertFalse((attempts[0].parent/'receipt.json').exists())
        with patch.object(correction,'_import_base',side_effect=AssertionError('must not import again')), \
                self.assertRaisesRegex(ValueError,'Interrupted|incomplete|inspection'):self.execute()

    def test_cleanup_timeout_never_falls_through_to_unbounded_context_wait(self):
        import io
        import subprocess
        class Process:
            pid=1234567
            def __init__(self):self.stdout=io.BytesIO();self.stderr=io.BytesIO();self.waits=[]
            def __enter__(self):return self
            def __exit__(self,*args):self.wait(timeout=None)
            def wait(self,timeout=None):
                self.waits.append(timeout)
                if timeout is None:raise AssertionError('unbounded Popen context wait')
                raise subprocess.TimeoutExpired('synthetic git',timeout)
        process=Process()
        class Streams:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def register(self,*args):pass
            def get_map(self):return {1:True}
        with patch.object(correction.subprocess,'Popen',return_value=process), \
                patch.object(correction.selectors,'DefaultSelector',return_value=Streams()), \
                patch.object(correction.os,'killpg'),patch.object(correction,'GIT_SECONDS',-1), \
                self.assertRaisesRegex(ValueError,'cleanup.*unconfirmed|unconfirmed.*cleanup'):
            correction._git(self.repo,'rev-parse','HEAD')
        self.assertEqual(process.waits,[10])
        self.assertTrue(process.stdout.closed);self.assertTrue(process.stderr.closed)


    def test_explicit_three_gib_ceiling_is_bound_into_approval_without_changing_default(self):
        default=self.prepare();large=self.prepare(max_object_mb=3072)
        self.assertEqual(default['plan']['max_object_mb'],1024)
        self.assertEqual(large['plan']['max_object_mb'],3072)
        self.assertNotEqual(default['plan_digest'],large['plan_digest'])
        with self.assertRaisesRegex(ValueError,'Exact current candidate plan'):
            self.prepare(max_object_mb=3072,execute=True,approved_digest=default['plan_digest'])
        self.assertFalse((self.q.state/'corrections').exists())

    def test_capacity_for_one_pack_plus_reserves_does_not_require_two_packs(self):
        from types import SimpleNamespace
        from kikiops import host_security
        # The real fixture is tiny. Simulate enough observed capacity for the
        # configured 1 GiB upper bound plus reserve, but not two pack copies.
        with patch.object(host_security.shutil,'disk_usage',return_value=SimpleNamespace(free=1280*1024*1024)):
            result=self.execute()
        self.assertTrue(result['correction_candidate'])



if __name__ == "__main__":
    unittest.main()
