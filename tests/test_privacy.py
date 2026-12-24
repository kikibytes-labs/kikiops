import importlib.util
import unittest
from pathlib import Path
from kikiops.privacy import findings

ROOT=Path(__file__).resolve().parent.parent
spec=importlib.util.spec_from_file_location("public_guard",ROOT/"scripts/check_public.py")
guard=importlib.util.module_from_spec(spec);spec.loader.exec_module(guard)

class PrivacyTests(unittest.TestCase):
    def test_no_values_returned(self):
        fake=b"ghp_"+b"A"*36
        self.assertEqual(findings(fake),["github-token"])
        self.assertNotIn(fake.decode(),str(findings(fake)))
    def test_manifest_and_local_terms(self):
        approved={"README.md"}
        self.assertEqual(guard.scan("state/queue.sqlite",b"",approved),["unlisted-public-path"])
        self.assertEqual(guard.scan("README.md",b"Fixture private identifier",approved,[b"private identifier"]),["local-sensitive-term"])
        self.assertEqual(guard.scan("README.md",b"generic text",approved),[])
        self.assertEqual(guard.scan("state/queue.sqlite",b"",{"state/queue.sqlite"}),["unlisted-public-path"])
    def test_staged_guard_uses_index_not_clean_worktree(self):
        import shutil,subprocess,tempfile,sys
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/"kikiops").mkdir();(root/"scripts").mkdir()
            for name in ("kikiops/privacy.py","kikiops/__init__.py","scripts/check_public.py"):
                shutil.copy(ROOT/name,root/name)
            (root/"public-manifest.txt").write_text("public-manifest.txt\nREADME.md\n")
            (root/"README.md").write_text("ghp_"+"A"*36+"\n")
            subprocess.run(["git","init","-q",d],check=True)
            subprocess.run(["git","-C",d,"add","public-manifest.txt","README.md"],check=True)
            (root/"README.md").write_text("clean worktree\n")
            p=subprocess.run([sys.executable,str(root/"scripts/check_public.py")],capture_output=True,text=True)
            self.assertEqual(p.returncode,1);self.assertIn("github-token",p.stderr)
            self.assertNotIn("A"*36,p.stderr)
    def test_staged_hook_available(self):
        self.assertTrue((ROOT/".githooks/pre-commit").is_file())
class SnapshotScreeningTests(unittest.TestCase):
    def setUp(self):
        import tempfile,subprocess
        from kikiops.config import Project
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        subprocess.run(["git","init","-q","-b","main",str(self.repo)],check=True)
        # Construct only synthetic scanner fixtures; no real key or account.
        self.marker=b"-----BEGIN "+b"PRIVATE KEY-----"
        (self.repo/"example.txt").write_bytes(b"format marker: "+self.marker+b"\n")
        self.project=Project("sample",self.repo,"example/sample","main",("correctness","reviewer"))
        self.commit()

    def tearDown(self):self.tmp.cleanup()

    def commit(self):
        import subprocess
        subprocess.run(["git","-C",str(self.repo),"add","."],check=True)
        subprocess.run(["git","-C",str(self.repo),"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","fixture"],check=True)
        self.head=subprocess.check_output(["git","-C",str(self.repo),"rev-parse","HEAD"]).decode().strip()

    def review(self,report):
        import json
        from dataclasses import replace
        path=self.root/"review.json"
        data={k:report[k] for k in ("schema","project","repository","head","scanner_digest")}
        data["findings"]=[dict(row,classification="non_secret",evidence="Verified isolated literal format marker; no key body exists in the exact source.") for row in report["findings"]]
        path.write_text(json.dumps(data));path.chmod(0o600)
        return replace(self.project,credential_review=path),data

    def test_inventory_contains_coordinates_never_content_and_default_still_blocks(self):
        import json
        from kikiops.runner import screen_snapshot,snapshot
        report=screen_snapshot(self.project,self.head)
        self.assertEqual(report["status"],"blocked")
        self.assertEqual(len(report["findings"]),1)
        row=report["findings"][0]
        self.assertEqual((row["path"],row["rule"],row["line"]),("example.txt","private-key",1))
        self.assertEqual((row["start"],row["end"]),(15,15+len(self.marker)))
        self.assertNotIn(self.marker.decode(),json.dumps(report))
        with self.assertRaisesRegex(ValueError,"credential"):
            with snapshot(self.project,self.head):self.fail("unreviewed model input")

    def test_exact_private_review_preserves_all_source_bytes_and_prompt_gate(self):
        from kikiops.runner import screen_snapshot,snapshot,_clear_model_input
        from kikiops.privacy import require_clear
        report=screen_snapshot(self.project,self.head);project,_=self.review(report)
        with snapshot(project,self.head) as (root,tree):
            self.assertEqual((tree/"example.txt").read_bytes(),(self.repo/"example.txt").read_bytes())
            self.assertFalse((tree/"review.json").exists())
        self.assertFalse(root.exists())
        for gate in (_clear_model_input,require_clear):
            with self.assertRaises(ValueError):gate(self.marker)

    def test_changed_head_bytes_rule_or_incomplete_review_refuses(self):
        import json
        from kikiops.runner import screen_snapshot,snapshot
        project,review=self.review(screen_snapshot(self.project,self.head))
        for key,value in (("head","f"*40),("scanner_digest","f"*64),("findings",[]),("project","other"),("repository","example/other")):
            changed=dict(review);changed[key]=value
            project.credential_review.write_text(json.dumps(changed))
            with self.subTest(key=key),self.assertRaises(ValueError):
                with snapshot(project,self.head):self.fail("stale review")
        project.credential_review.write_text(json.dumps(review))
        (self.repo/"example.txt").write_bytes(b"new line\n"+self.marker+b"\n")
        self.commit()
        with self.assertRaises(ValueError):
            with snapshot(project,self.head):self.fail("changed source")

    def test_unverified_classification_and_unsafe_review_file_refuse(self):
        import json
        from kikiops.runner import screen_snapshot,snapshot
        project,review=self.review(screen_snapshot(self.project,self.head))
        for classification,evidence in (("unresolved","The provenance remains unresolved despite an otherwise complete record."),("non_secret","test"),("secret","This is sensitive and must never be permitted by a source review.")):
            review["findings"][0].update(classification=classification,evidence=evidence)
            project.credential_review.write_text(json.dumps(review))
            with self.assertRaises(ValueError):
                with snapshot(project,self.head):self.fail("unverified classification")
        project,_=self.review(screen_snapshot(self.project,self.head));project.credential_review.chmod(0o644)
        with self.assertRaises(ValueError):
            with snapshot(project,self.head):self.fail("public approval")

    def test_serialized_proposal_source_and_manual_payload_never_bypass_prompt_scanning(self):
        import json
        from kikiops.config import Config
        from kikiops.runner import screen_snapshot,run_analysis
        value='api_key = "'+'Z'*32+'"\n'
        (self.repo/"example.py").write_text(value);self.commit()
        project,_=self.review(screen_snapshot(self.project,self.head))
        state=self.root/"state";state.mkdir(mode=0o700)
        cfg=Config(state,{"sample":project},1,30,5,True,allow_existing_chatgpt_usage=True,live_proposals=True)
        calls=[]
        def invoke(*args):
            calls.append(True)
            return {"summary":"Fixture","changes":[],"evidence":[]}
        payload={"kind":"proposal","head":self.head,"paths":["example.py"]}
        task={"id":1,"project":"sample","role":"correctness","title":"Bounded fixture proposal","payload":json.dumps(payload)}
        with self.assertRaises(ValueError):run_analysis(task,cfg,invoke=invoke)
        self.assertEqual(calls,[])
        payload={"kind":"manual","head":self.head,"nested":{"input":value}}
        task["payload"]=json.dumps(payload)
        with self.assertRaises(ValueError):run_analysis(task,cfg,invoke=invoke)
        self.assertEqual(calls,[])

    def test_failed_materialization_never_prints_sensitive_filename(self):
        import contextlib,io,json,subprocess
        from kikiops.cli import main
        def git(*args,data=None):
            return subprocess.check_output(["git","-C",str(self.repo),*args],input=data).strip()
        oid=git("hash-object","-w","--stdin",data=b"ordinary source\n")
        name="ghp_"+"Q"*300+".txt"
        tree=git("mktree",data=b"100644 blob "+oid+b"\t"+name.encode()+b"\n")
        head=git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit-tree",tree.decode(),"-p",self.head,data=b"long path fixture\n").decode()
        cfg=self.root/"config.json"
        cfg.write_text(json.dumps({"state":str(self.root/"state"),"projects":[{"name":"sample","path":str(self.repo)}]}));cfg.chmod(0o600)
        out=io.StringIO();err=io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            self.assertEqual(main(["--config",str(cfg),"screen-snapshot","sample",head]),1)
        self.assertNotIn(name,out.getvalue()+err.getvalue())

    def test_replacement_ref_cannot_change_reported_exact_source(self):
        import subprocess
        from kikiops.runner import snapshot
        old=self.head
        (self.repo/"example.txt").write_text("replacement hides the marker\n");self.commit()
        subprocess.run(["git","-C",str(self.repo),"replace",old,self.head],check=True)
        with self.assertRaises(ValueError):
            with snapshot(self.project,old):self.fail("replacement hid a finding")

    def test_scanning_filesystem_errors_are_sanitized_too(self):
        from unittest.mock import patch
        from kikiops.runner import screen_snapshot
        name="ghp_"+"Q"*36
        with patch("kikiops.runner.mmap.mmap",side_effect=OSError(5,"read failed",name)):
            with self.assertRaises(ValueError) as error:screen_snapshot(self.project,self.head)
        self.assertNotIn(name,str(error.exception))

    def test_maximum_findings_review_round_trip(self):
        from kikiops.runner import screen_snapshot,snapshot
        (self.repo/"example.txt").write_bytes((self.marker+b"\n")*1000);self.commit()
        report=screen_snapshot(self.project,self.head)
        self.assertEqual(len(report["findings"]),1000)
        project,_=self.review(report)
        with snapshot(project,self.head) as (_,tree):
            self.assertEqual((tree/"example.txt").read_bytes(),(self.repo/"example.txt").read_bytes())

    def test_path_denials_cannot_be_reviewed_away(self):
        from kikiops.runner import screen_snapshot,snapshot
        (self.repo/"key.pem").write_text("not a real key\n");self.commit()
        report=screen_snapshot(self.project,self.head)
        self.assertTrue(any(row["rule"]=="credential-path" for row in report["findings"]))
        self.assertNotIn("key.pem",str(report))
        project,_=self.review(report)
        with self.assertRaises(ValueError):
            with snapshot(project,self.head):self.fail("path exception")

    def test_credential_in_filename_is_not_emitted(self):
        import json
        from kikiops.runner import screen_snapshot
        name="ghp_"+"B"*36+".txt"
        (self.repo/name).write_bytes(self.marker);self.commit()
        report=screen_snapshot(self.project,self.head)
        self.assertNotIn(name,json.dumps(report))
        self.assertTrue(any(row["rule"]=="credential-path" for row in report["findings"]))

    def test_finding_limit_fails_closed_and_reports_each_occurrence(self):
        from kikiops.privacy import match_locations
        data=b"x\n"+self.marker+b"\n"+self.marker
        rows=match_locations(data,limit=2)
        self.assertEqual([row["line"] for row in rows],[2,3])
        with self.assertRaises(ValueError):match_locations(data,limit=1)

    def test_cli_is_read_only_and_loads_review_only_from_private_sibling(self):
        import contextlib,io,json
        from kikiops.cli import main
        from kikiops.config import load
        cfg=self.root/"config.json"
        raw={"state":str(self.root/"state"),"projects":[{"name":"sample","path":str(self.repo),
             "repository":"example/sample","credential_review":"review.json"}]}
        cfg.write_text(json.dumps(raw));cfg.chmod(0o600)
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config",str(cfg),"screen-snapshot","sample",self.head]),1)
        report=json.loads(out.getvalue());self.assertEqual(report["model_calls"],0)
        self.assertFalse((self.root/"state").exists())
        self.assertFalse((self.root/"review.json").exists())
        for value in ("../review.json",str(self.root/"review.json"),True,"config.json"):
            raw["projects"][0]["credential_review"]=value;cfg.write_text(json.dumps(raw))
            with self.assertRaises(ValueError):load(cfg)

    def test_review_coordinates_and_file_digest_are_not_wildcards(self):
        import json
        from copy import deepcopy
        from kikiops.runner import screen_snapshot,snapshot
        project,review=self.review(screen_snapshot(self.project,self.head))
        for key,value in (("start",False),("end",1),("blob_sha256","0"*64),("path","*.txt"),("rule","api-token")):
            changed=deepcopy(review);changed["findings"][0][key]=value
            project.credential_review.write_text(json.dumps(changed))
            with self.subTest(key=key),self.assertRaises(ValueError):
                with snapshot(project,self.head):self.fail("changed finding")

if __name__=="__main__":unittest.main()
