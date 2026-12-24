import tempfile
import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import unittest
from unittest.mock import patch
from kikiops.config import load, live_providers_authorized
from kikiops.pilot import run, run_prepared, _git, FIXTURES, _host_config
from kikiops.providers import Pause
from kikiops.store import Queue

class PilotTests(unittest.TestCase):
    ACKS={"existing_subscription":True,"no_paid_overage":True,"isolated_host":True}

    def test_codex_only_one_shot_uses_exact_fixture_and_persists_no_live_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"pilot"
            result=run(root,provider="codex")
            cfg_path=Path(result["config"]);original=cfg_path.read_bytes()
            cfg=load(cfg_path);self.assertEqual(set(cfg.providers),{"codex"})
            self.assertFalse(live_providers_authorized(cfg))
            calls=[]
            def resolve(provider):
                self.assertEqual(provider,"codex")
                def invoke(config,outer,tree,schema,prompt):
                    self.assertTrue(live_providers_authorized(config))
                    self.assertFalse(config.background_enabled);self.assertFalse(config.live_proposals)
                    self.assertIsNone(config.projects["pilot"].repository)
                    self.assertEqual({p.name:p.read_text() for p in tree.iterdir()},FIXTURES)
                    calls.append(prompt)
                    return {"summary":"Fixture analysis","risk":"UNKNOWN","status":"complete","findings":[],"evidence":[],"next_step":"Inspect fixture"}
                return invoke
            with self.assertRaisesRegex(ValueError,"acknowledgments"):
                run_prepared(root,provider="codex",adapter_resolver=resolve)
            self.assertEqual(calls,[])
            receipt=run_prepared(root,provider="codex",adapter_resolver=resolve,**self.ACKS)
            self.assertEqual(receipt["status"],"reports_received")
            self.assertEqual(receipt["provider_mode"],"injected_fixture")
            self.assertEqual(receipt["dispatch_reservations"],2);self.assertEqual(len(calls),2)
            self.assertFalse(receipt["billing_entitlement_verified"])
            self.assertFalse(receipt["independent_review_verified"])
            self.assertEqual(cfg_path.read_bytes(),original)
            with self.assertRaisesRegex(ValueError,"already attempted"):
                run_prepared(root,provider="codex",adapter_resolver=resolve,**self.ACKS)
            self.assertEqual(len(calls),2)
            self.assertEqual(_git(cfg.projects["pilot"].path,"remote"),"")

    def test_prepared_pilot_rejects_changed_config_scope_and_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp).resolve()
            def refuse(*_):self.fail("unexpected adapter")
            root=base/"config";report=run(root,provider="codex")
            path=Path(report["config"]);cfg=json.loads(path.read_text());cfg["projects"][0]["repository"]="example/example"
            path.write_text(json.dumps(cfg))
            with self.assertRaisesRegex(ValueError,"config differs"):
                run_prepared(root,provider="codex",adapter_resolver=refuse,**self.ACKS)
            root=base/"source";report=run(root,provider="codex");repo=root/"fixture-repo"
            (repo/"calc.py").write_text("value = 42\n")
            _git(repo,"add","calc.py");_git(repo,"commit","-m","Modified fixture")
            with self.assertRaisesRegex(ValueError,"committed content differs"):
                run_prepared(root,provider="codex",adapter_resolver=refuse,**self.ACKS)
            root=base/"queue";report=run(root,provider="codex")
            q=Queue(Path(report["state"]))
            try:q.enqueue("pilot","correctness","other","P0","Other task",{"kind":"manual","head":report["head"]})
            finally:q.close()
            with self.assertRaisesRegex(ValueError,"queue differs"):
                run_prepared(root,provider="codex",adapter_resolver=refuse,**self.ACKS)

    def test_prepared_provider_binding_rejects_valid_substitutions_before_dispatch(self):
        from kikiops.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"pilot";report=run(root,provider="codex")
            path=Path(report["config"]);original=path.read_bytes()
            def refuse(*_):self.fail("unexpected adapter")
            flags=["--acknowledge-existing-subscription","--acknowledge-no-paid-overage","--acknowledge-isolated-host"]
            with patch("kikiops.pilot.resolve_adapter",side_effect=refuse),redirect_stdout(StringIO()),redirect_stderr(StringIO()):
                self.assertEqual(main(["pilot","--run-prepared",str(root),*flags]),1)
                self.assertEqual(main(["pilot","--run-prepared",str(root),"--provider","claude",*flags]),1)
            with self.assertRaisesRegex(ValueError,"Explicit prepared pilot provider"):
                run_prepared(root,adapter_resolver=refuse,**self.ACKS)
            for replacement in ("claude","mixed"):
                with self.subTest(replacement=replacement):
                    path.write_text(json.dumps(_host_config(root,replacement)))
                    with self.assertRaisesRegex(ValueError,"config differs"):
                        run_prepared(root,provider="codex",adapter_resolver=refuse,**self.ACKS)
                    with self.assertRaisesRegex(ValueError,"binding differs"):
                        run_prepared(root,provider=replacement,adapter_resolver=refuse,**self.ACKS)
            path.write_bytes(original)
            q=Queue(Path(report["state"]))
            try:
                self.assertEqual(q.snapshot()["counts"],{"ready":2})
                self.assertEqual(q.usage_count(),0)
                self.assertIsNone(q.control("host_pilot_attempted"))
                q.db.execute("DELETE FROM control WHERE key='host_pilot_binding'")
            finally:q.close()
            # A fixture prepared by an older version must fail closed.
            with self.assertRaisesRegex(ValueError,"binding differs"):
                run_prepared(root,provider="codex",adapter_resolver=refuse,**self.ACKS)
            q=Queue(Path(report["state"]))
            try:
                self.assertEqual(q.usage_count(),0)
                self.assertIsNone(q.control("host_pilot_attempted"))
            finally:q.close()

    def test_explicit_prepared_claude_and_mixed_routes_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            for selected,want in (("claude",["claude","claude"]),("mixed",["claude","codex"])):
                with self.subTest(selected=selected):
                    root=Path(tmp).resolve()/selected;run(root,provider=selected);calls=[]
                    def resolve(name):
                        calls.append(name)
                        return lambda *_:{"summary":"Fixture analysis","risk":"UNKNOWN","status":"complete","findings":[],"evidence":[],"next_step":"Inspect"}
                    receipt=run_prepared(root,provider=selected,adapter_resolver=resolve,**self.ACKS)
                    self.assertEqual(receipt["provider"],selected)
                    self.assertEqual(receipt["status"],"reports_received")
                    self.assertEqual(sorted(calls),sorted(want))

    def test_prepared_pilot_halts_on_provider_failure_without_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"pilot";report=run(root,provider="codex");calls=[]
            def resolve(name):
                def invoke(*args):calls.append(name);raise Pause("fixture quota")
                return invoke
            receipt=run_prepared(root,provider="codex",adapter_resolver=resolve,**self.ACKS)
            self.assertEqual(receipt["status"],"incomplete")
            self.assertEqual(receipt["dispatch_reservations"],1)
            self.assertEqual(calls,["codex"])
            self.assertFalse(load(Path(report["config"])).live_analysis)
            with self.assertRaisesRegex(ValueError,"already attempted"):
                run_prepared(root,provider="codex",adapter_resolver=resolve,**self.ACKS)
            self.assertEqual(calls,["codex"])

    def test_cli_prepared_pilot_blocks_competing_task_and_bounds_dispatch(self):
        from kikiops.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"pilot"
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["pilot","--prepare",str(root),"--provider","codex"]),0)
            with redirect_stdout(StringIO()),redirect_stderr(StringIO()):
                self.assertEqual(main(["pilot","--run-prepared",str(root)]),1)
            calls=[]
            def resolve(name):
                def invoke(config,*args):
                    calls.append(name)
                    q=Queue(config.state)
                    try:q.enqueue("pilot","correctness","extra","P0","Unapproved competing task",{"kind":"manual","head":"b"*40})
                    finally:q.close()
                    return {"summary":"Fixture analysis","risk":"UNKNOWN","status":"complete","findings":[],"evidence":[],"next_step":"Inspect"}
                return invoke
            # The CLI invokes the production pilot runner; only the model boundary is injected.
            out=StringIO()
            with patch("kikiops.pilot.resolve_adapter",side_effect=resolve),redirect_stdout(out):
                self.assertEqual(main(["pilot","--run-prepared",str(root),"--provider","codex","--acknowledge-existing-subscription",
                    "--acknowledge-no-paid-overage","--acknowledge-isolated-host"]),1)
            report=json.loads(out.getvalue())
            self.assertEqual(report["dispatch_reservations"],2);self.assertEqual(report["structured_reports"],1)
            self.assertEqual(calls,["codex"])
            self.assertFalse(load(root/"pilot-config.json").live_analysis)
            with self.assertRaisesRegex(ValueError,"already attempted"):
                run_prepared(root,provider="codex",adapter_resolver=resolve,**self.ACKS)
            self.assertEqual(calls,["codex"])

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
