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
if __name__=="__main__":unittest.main()
