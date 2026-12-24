"""Real local Git fixtures across ecosystems, no package manager or network."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from kikiops.config import Project
from kikiops.dependencies import inventory

class DependencyInventoryTest(unittest.TestCase):
    def test_exact_snapshot_manifest_changes_across_codebases(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            def git(*args):return subprocess.check_output(["git","-C",d,*args],stderr=subprocess.DEVNULL).decode().strip()
            git("init","-b","main");git("config","user.name","Fixture");git("config","user.email","fixture@example.invalid")
            for name in ("python/pyproject.toml","python/uv.lock","web/package.json","web/package-lock.json",
                         "mobile/pubspec.yaml","mobile/pubspec.lock","service/pom.xml","service/Main.java",
                         "other/go.mod","other/go.sum"):
                p=root/name;p.parent.mkdir(exist_ok=True);p.write_text("fixture v1")
            git("add",".");git("commit","-m","base");base=git("rev-parse","HEAD")
            (root/"web/package.json").write_text("fixture v2")
            (root/"web/package-lock.json").unlink()
            (root/"service/Main.java").write_text("changed")
            git("add","-A");git("commit","-m","change");head=git("rev-parse","HEAD")
            (root/"mobile/pubspec.yaml").write_text("uncommitted data")
            p=Project("fixture",root,None,"main",("maintenance",))
            report=inventory(p,head,base)
            records={r["path"]:r for r in report["files"]}
            self.assertEqual({r["ecosystem"] for r in records.values()},{"python","node","dart","maven","go"})
            self.assertEqual({r["path"] for r in records.values() if r["changed"]},{"web/package.json","web/package-lock.json"})
            self.assertFalse(records["web/package-lock.json"]["present_at_head"])
            self.assertEqual(report["changed_other_files"],1)
            self.assertEqual(report["risk"],"UNASSESSED")
            self.assertFalse(report["merge_authorized"])
            self.assertFalse(report["network_accessed"])
            self.assertFalse(report["package_manager_executed"])
            self.assertEqual(git("status","--porcelain"),"M mobile/pubspec.yaml")
            with self.assertRaises(ValueError):inventory(p,"HEAD")
            with self.assertRaises(ValueError):inventory(p,head,"f"*40)

if __name__=="__main__":unittest.main()
