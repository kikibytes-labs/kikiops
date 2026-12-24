import tempfile
from pathlib import Path
import unittest
from kikiops.config import load, live_providers_authorized
from kikiops.pilot import run, _git
from kikiops.store import Queue

class PilotTests(unittest.TestCase):
    def test_disposable_workflow(self):
        report=run()
        self.assertEqual(report["processed_tasks"],6)
        self.assertEqual(report["counts"],{"complete":2,"waiting_owner":3,"waiting_ci":1})
        self.assertEqual(report["live_model_calls"],0)
        self.assertTrue(report["integration_lane_simulated"])
        self.assertEqual(report["github_writes"],0)
        self.assertEqual(report["hosted_ci_runs"],0)
        self.assertFalse(report["real_provider_validation"])

    def test_preparation_disabled_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"pilot"
            report=run(root)
            config=Path(report["config"]);cfg=load(config)
            self.assertEqual(root.stat().st_mode&0o777,0o700)
            self.assertEqual(config.stat().st_mode&0o777,0o600)
            self.assertFalse(cfg.live_analysis)
            self.assertFalse(cfg.live_proposals)
            self.assertFalse(live_providers_authorized(cfg))
            self.assertFalse(cfg.background_enabled)
            project=cfg.projects["pilot"]
            self.assertIsNone(project.repository)
            self.assertEqual(_git(project.path,"remote"),"")
            q=Queue(cfg.state)
            try:self.assertEqual(q.snapshot()["counts"],{"ready":2})
            finally:q.close()
            with self.assertRaises(ValueError):run(root)
            self.assertEqual(load(config),cfg)

    def test_reject_inside_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            (root/".git").mkdir()
            with self.assertRaises(ValueError):run(root/"pilot")
            self.assertFalse((root/"pilot").exists())
