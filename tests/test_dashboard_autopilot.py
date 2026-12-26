"""Exercise the actual queue without contacting a VM, GitHub or a model."""
import http.client
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from test_autonomy import Fixture, candidate
from kikiops import autopilot
from kikiops.dashboard import project_view
from kikiops.dashboard_host import AutopilotView
from kikiops.dashboard_security import make_server
from kikiops.dashboard_snapshot import handle, read


class AutopilotDashboard(Fixture, unittest.TestCase):
    def status(self, task=0, review=0):
        return project_view(read(self.cfg.state, "fixture", selected=task), task_id=task, review_id=review, live=True)

    def held(self):
        self.found = [candidate(changes_business_logic=True)]
        self.work()
        alert, = self.status()["alerts"]
        return self.status(alert["id"],alert["review_id"])["owner"]

    def decide(self, view, action, feedback=""):
        return handle(self.cfg, self.project, dict(action=action, finding=view["finding"], revision=view["revision"], feedback=feedback))

    def test_rework_returns_a_new_opinion_on_the_same_finding_and_drop_ends_it(self):
        owner = self.held()
        self.assertTrue(self.decide(owner, "deny", "Check the other rule"))
        self.assertEqual(self.status()["alerts"], [])
        self.assertFalse(self.decide(owner, "approve"))
        self.work()
        alert, = self.status()["alerts"]
        view = self.status(alert["id"])
        self.assertEqual(view["review"]["id"], owner["finding"])
        self.assertEqual(view["detail"]["phase"], "rework")
        self.assertIn("Check the other rule", self.prompts[-1])
        self.assertFalse(self.decide(owner, "approve"))
        self.assertTrue(self.decide(view["owner"], "drop", "No longer necessary"))
        self.assertFalse(self.decide(view["owner"], "approve"))
        self.assertEqual(self.status()["alerts"], [])
        self.assertEqual(self.findings()[0]["status"], "dropped")
        self.assertNotIn("author", self.calls)

    def test_approval_preserves_review_and_does_not_treat_held_tasks_as_owner_alerts(self):
        owner = self.held()
        self.assertTrue(self.decide(owner, "approve"))
        self.work()
        row, = self.status()["reviews"]["entries"]
        view = self.status(row["id"])
        self.assertEqual(view["alerts"], [])
        self.assertEqual(view["review"]["id"], owner["finding"])
        self.assertTrue(view["review"]["approved"])
        self.assertTrue({"discovery","implementation","review","validation"} <= {s["phase"] for s in view["review"]["steps"]})
        self.assertTrue(view["evidence"]["checks"])
        self.assertTrue(view["evidence"]["patches"])
        patch_id = view["evidence"]["patches"][0]["task"]
        diff = handle(self.cfg, self.project, dict(action="patch",selected=patch_id))
        self.assertIn("+",diff["text"])
        self.assertNotIn(diff["text"], json.dumps(view))

    def test_two_owner_findings_from_one_discovery_keep_independent_decisions(self):
        self.found = [candidate(title="One",risk="HIGH"),candidate(title="Two",changes_business_logic=True)]
        self.work()
        a,b = self.status()["alerts"]
        self.assertEqual(a["id"], b["id"])
        owner = self.status(b["id"], b["review_id"])["owner"]
        self.assertEqual(owner["finding"], b["review_id"])
        self.decide(owner,"drop")
        self.assertEqual([r["review_id"] for r in self.status()["alerts"]],[a["review_id"]])

    def test_stop_survives_a_refresh_and_start_never_bypasses_recovery(self):
        self.assertTrue(handle(self.cfg,self.project,{"action":"stop","cycle":True}))
        self.assertTrue(self.status()["paused"])
        self.assertTrue(handle(self.cfg,self.project,{"action":"start"}))
        self.assertFalse(self.status()["paused"])
        self.q.pause("fixture",recovery=True,operator=True)
        self.assertTrue(handle(self.cfg,self.project,{"action":"start"}))
        self.assertEqual([self.q.control(k) for k in ("operator_paused","recovery_pending","paused")],["0","1","1"])

    def test_start_leaves_every_pause_but_the_owners_to_the_session(self):
        self.q.pause("Usage limit")
        self.assertTrue(handle(self.cfg,self.project,{"action":"start"}))
        self.assertEqual(self.q.control("paused"),"1")

    def test_a_session_that_died_is_not_running_and_stop_leaves_no_pause(self):
        from kikiops.store import controller_lock
        real = type(self.q).heartbeat
        with patch.object(type(self.q),"heartbeat",lambda q,state,reason=None:state=="stopped" or real(q,state,reason)):
            self.crash("check")
        view = self.status()
        self.assertEqual((view["controller_state"],view["session"]["phase"],view["running"]),("dispatching","stopped",None))
        self.assertIn("interrupted",[t["status"] for t in view["tasks"]])
        self.assertTrue(handle(self.cfg,self.project,{"action":"stop"}))
        self.assertNotEqual(self.q.control("paused"),"1")
        with controller_lock(self.cfg.state):
            self.assertEqual(self.status()["session"]["phase"],"running")
            self.assertTrue(handle(self.cfg,self.project,{"action":"stop"}))
            self.assertEqual(self.status()["session"]["phase"],"stopping")
        self.q.resume()
        # Between two VM sessions the Mac's cycle is what must stop.
        self.assertTrue(handle(self.cfg,self.project,{"action":"stop","cycle":True}))
        self.assertEqual(self.q.control("operator_paused"),"1")

    def test_nightly_checks_are_not_queued_in_an_ordinary_run(self):
        self.nightly(broken=False)
        real,seen = self.run_task,[]
        def run(task):
            view = handle(self.cfg,self.project,{"action":"status","selected":task["id"]})
            seen.append((json.loads(task["payload"]).get("checks"),[c["name"] for t in view["tasks"] if t["id"]==task["id"] for c in t["checks"]]))
            return real(task)
        self.run_task = run
        self.work()
        self.assertIn((None,["regression"]),seen)
        self.assertTrue(all(names==(asked or ["regression"]) or not names for asked,names in seen))

    def nightly(self, broken):
        self.style_check(broken)
        self.write_plan(nightly_checks=["style"])

    def test_a_fix_that_waits_says_why_and_is_not_shown_as_failed(self):
        self.style_check(broken=True)
        self.work()
        row, = [r for r in self.status()["reviews"]["entries"] if r["title"]=="The value is one instead of two"]
        self.assertEqual(row["status"],"waiting_ci")
        self.assertEqual(row["waiting"],"The base branch itself fails style. This fix continues when it passes there.")
        view = self.status(row["id"],row["review_id"])
        self.assertEqual(view["review"]["note"],row["waiting"])
        self.assertEqual([c["waiting"] for c in view["ci"]["entries"] if c["review_id"]==row["review_id"]],[row["waiting"]])
        self.setUp()
        self.final = {"decision":"checks_needed","findings":["The device build did not run"]}
        self.work();self.publish();self.observed();self.work()
        row, = self.status()["reviews"]["entries"]
        self.assertEqual(row["status"],"waiting_ci")
        self.assertIn("The device build did not run",row["waiting"])

    def test_a_note_that_resembles_a_credential_is_refused_by_name(self):
        owner = self.held()
        self.assertEqual(self.decide(owner,"deny",'password = "'+"abcdefghi"*3+'"'),"withheld")
        self.assertEqual(self.findings()[0]["status"],"owner")
        self.assertTrue(self.decide(owner,"drop"))


class HostTests(unittest.TestCase):
    def view(self):
        settings = dict(limactl="/usr/bin/true", source="/s", vm="v", config="/c", project="p", enrollment={"controller_id":"c"})
        with (patch.object(AutopilotView, "settings", return_value=({}, settings)), patch("kikiops.dashboard_host.LimaBridge"),
              patch("kikiops.dashboard_host.outside_source", side_effect=Path)):
            view = AutopilotView("/private/autopilot.json")
        view.settings = lambda: view.configuration
        return view

    def test_a_running_cycle_stops_after_its_step_when_the_dashboard_ends(self):
        from kikiops import dashboard
        view,entered,leave,seen = self.view(),threading.Event(),threading.Event(),[]
        def cycle(path, stopped):
            entered.set();leave.wait(5);seen.append(stopped())
            return {"status":"finished"}
        with (patch.object(autopilot,"run",cycle), patch("kikiops.dashboard_host.subprocess.Popen") as awake, patch("kikiops.dashboard_host.AutopilotView",return_value=view),
              patch.object(dashboard,"serve_dashboard",side_effect=KeyboardInterrupt), patch("builtins.print") as said):
            self.assertFalse(view.close());said.assert_not_called()
            view.stop.clear()
            self.assertTrue(view.start())
            entered.wait(5)
            self.assertIn("caffeinate",awake.call_args.args[0][0])
            awake.return_value.terminate.assert_not_called()
            with self.assertRaises(KeyboardInterrupt):
                dashboard.serve(None,0,autopilot="x")
            said.assert_called_once()
            self.assertIn("after its current step",said.call_args.args[0])
            leave.set();view.worker.join(5)
            awake.return_value.terminate.assert_called_once_with()
        self.assertEqual(seen,[True])

    def test_a_stopped_cycle_does_not_wait_for_the_vm_session(self):
        bridge = Mock()
        bridge.call.return_value = {"running":True,"progress":1}
        waits = []
        self.assertFalse(autopilot.session(bridge,None,sleep=waits.append,stopped=lambda:len(waits)==2))
        self.assertEqual(len(waits),2)

    def test_a_stop_during_start_wins(self):
        view = self.view()
        def call(action, **fields):
            if action=="start":view.stop.set()
            return True
        view.call = call
        with patch.object(autopilot,"run") as run, patch("kikiops.dashboard_host.subprocess.Popen"):
            view.command("start");view.worker.join(5)
            run.assert_not_called()

    def test_readers_share_one_vm_call_and_a_failed_one_is_never_reused(self):
        import subprocess
        view,calls,release = self.view(),[],threading.Event()
        def run(command, **options):
            calls.append(json.loads(options["input"])["action"]);release.wait(5)
            return subprocess.CompletedProcess(command,len(calls)==2,b"{}",b"")
        with patch("kikiops.dashboard_host.subprocess.run",run), patch("kikiops.dashboard_host.project_view",side_effect=lambda *a,**k:{"session":{}}):
            readers = [threading.Thread(target=view.status) for _ in range(5)]
            for r in readers:r.start()
            release.set()
            for r in readers:r.join(5)
            self.assertEqual(calls,["status"])
            view.until = 0
            with self.assertRaises(ValueError):view.status()
            view.status()
            self.assertEqual(len(calls),3)
            view.call("stop");view.status()
            self.assertEqual(calls[3:],["stop","status"])

    def test_a_slow_local_connection_never_holds_up_a_command(self):
        import socket
        host = Mock();host.command.return_value = True
        page = (Path(__file__).resolve().parents[1]/"kikiops"/"dashboard.html").read_bytes()
        server,token = make_server(page, lambda:{}, 0, host=host)
        with server:
            threading.Thread(target=server.serve_forever,kwargs={"poll_interval":0.01},daemon=True).start()
            with socket.create_connection(("127.0.0.1",server.server_port)) as slow:
                slow.sendall(b"GET / HTTP/1.1\r\nX: ")
                c = http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=2)
                c.request("POST","/api/stop",headers={"Authorization":"Bearer "+token,"Origin":f"http://127.0.0.1:{server.server_port}"})
                self.assertEqual(c.getresponse().status,202);c.close()
            server.shutdown()

    @unittest.skipUnless(Path("/bin/zsh").exists(), "The launcher is a macOS zsh script")
    def test_the_launcher_finds_its_configuration_or_says_what_to_do(self):
        import subprocess,tempfile
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp);fake = home/"bin";fake.mkdir()
            (fake/"python3").write_text('#!/bin/sh\necho "$@"\n');(fake/"python3").chmod(0o755)
            copy = home/"Start.command";copy.write_text((root/"Start KikiOps.command").read_text().replace("#!/bin/zsh -l","#!/bin/zsh -f"));copy.chmod(0o755)
            run = lambda **env:subprocess.run(["/bin/zsh","-f",str(copy)],capture_output=True,text=True,env={"HOME":tmp,"PATH":f"{fake}:/usr/bin:/bin",**env})
            missing = run();self.assertEqual(missing.returncode,1);self.assertIn(".config/kikiops/dashboard-path",missing.stdout)
            saved = home/".config/kikiops";saved.mkdir(parents=True);(saved/"dashboard-path").write_text("/private/a b.json\n")
            self.assertIn("--autopilot-config /private/a b.json --port",run().stdout)
            self.assertIn("--autopilot-config /other.json",run(KIKIOPS_AUTOPILOT_CONFIG="/other.json").stdout)
            self.assertEqual(run(KIKIOPS_AUTOPILOT_CONFIG="relative.json").returncode,1)

    def test_only_a_confirmed_approval_or_rework_starts_another_cycle(self):
        view = AutopilotView.__new__(AutopilotView)
        view.call = Mock(return_value=True)
        view.stop = threading.Event()
        view.start = Mock()
        view.decide(1, "drop", "x", "")
        view.start.assert_not_called()
        view.decide(1, "approve", "x", "")
        view.decide(2, "deny", "y", "please reconsider")
        self.assertEqual(view.start.call_count,2)
        view.call.return_value = "held"
        self.assertTrue(view.decide(3, "approve", "z", ""))
        self.assertEqual(view.start.call_count,2)
        view.call.return_value = False
        self.assertFalse(view.decide(2,"approve","y",""))
        self.assertEqual(view.start.call_count,2)

    def test_the_start_and_stop_buttons_reach_the_controller(self):
        settings = dict(limactl="/usr/bin/true", source="/s", vm="v", config="/c", project="p", enrollment={"controller_id":"c"})
        with (patch.object(AutopilotView, "settings", return_value=({}, settings)), patch("kikiops.dashboard_host.LimaBridge"),
              patch("kikiops.dashboard_host.outside_source", side_effect=Path)):
            view = AutopilotView("/private/autopilot.json")
        view.call = Mock(return_value=True)
        view.start = Mock(return_value=True)
        self.assertTrue(view.command("start"))
        view.start.assert_called_once_with()
        self.assertTrue(view.command("stop"))
        self.assertTrue(view.stop.is_set())
        self.assertEqual([c.args for c in view.call.call_args_list], [("start",),("stop",)])
        self.assertEqual(view.call.call_args.kwargs, {"cycle":False})
        self.assertFalse(view.command("restart"))

    def test_cooperative_stop_before_next_host_step(self):
        calls = []
        autopilot.cycle([("first", lambda:calls.append(1) or True),("next", lambda:calls.append(2))],
                        lambda:calls.append(3), self.fail, stopped=lambda:bool(calls))
        self.assertEqual(calls,[1])

    def test_decision_needs_origin_bearer_and_exact_fields(self):
        page = (Path(__file__).resolve().parents[1]/"kikiops"/"dashboard.html").read_bytes()
        host = Mock()
        server,token = make_server(page, lambda:{}, 0, host=host)
        with server:
            thread = threading.Thread(target=server.serve_forever,kwargs={"poll_interval":0.01},daemon=True)
            thread.start()
            try:
                def request(origin=None, token=token, **extra):
                    c = http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=2)
                    headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
                    if origin:headers["Origin"]=origin
                    try:
                        c.request("POST","/api/findings/1/drop",json.dumps(dict(revision="1"*64,feedback="",**extra)),headers)
                        return c.getresponse().status
                    finally:c.close()
                local=f"http://127.0.0.1:{server.server_port}"
                self.assertEqual(request(),403)
                self.assertEqual(request("http://example.invalid"),403)
                self.assertEqual(request(local,"wrong"),401)
                self.assertEqual(request(local,extra=True),400)
                host.decide.assert_not_called()
                host.decide.return_value = "withheld"
                self.assertEqual(request(local),422)
                host.decide.reset_mock(return_value=True)
                self.assertEqual(request(local),202)
                host.decide.assert_called_once_with(1,"drop",revision="1"*64,feedback="")
            finally:
                server.shutdown()
                thread.join(timeout=2)
