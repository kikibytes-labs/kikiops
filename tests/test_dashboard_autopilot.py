"""Exercise the actual queue without contacting a VM, GitHub or a model."""
import http.client
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from dataclasses import replace

from test_autonomy import FIX, Fixture, candidate
from kikiops import autonomy, autopilot
from kikiops.config import ProviderPolicy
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

    def entry(self, title="The value is one instead of two"):
        snapshot = handle(self.cfg,self.project,{"action":"status","selected":0})
        row, = [r for r in project_view(snapshot,live=True)["reviews"]["entries"] if r["title"]==title]
        return row, project_view(handle(self.cfg,self.project,{"action":"status","selected":row["id"]}),task_id=row["id"],review_id=row["review_id"],live=True)

    def press(self, view, **changes):
        action = view["review"]["action"]
        return handle(self.cfg,self.project,dict(action,feedback="",**changes))

    def failed_once(self):
        self.fix = {**FIX,"core.py":"value = 3\n"}
        self.work()
        self.assertEqual((self.findings()[0]["status"],self.findings()[0]["attempts"]),("open",1))
        self.fix = FIX

    def test_an_open_finding_says_what_it_waits_for_and_shows_the_failed_try_as_earlier(self):
        import re
        self.failed_once()
        row,view = self.entry()
        self.assertEqual(row["status"],"open")
        self.assertRegex(row["next"],r"^Waits for the next daily cycle (tomorrow )?at 13:00$")
        self.assertEqual((view["review"]["next"],view["review"]["tries"]),(row["next"],1))
        self.assertEqual([c["earlier"] for c in view["ci"]["entries"]],[True])
        # The rules themselves answer, so a changed limit changes the text.
        self.assertTrue(self.press(view))
        self.cfg = replace(self.cfg,daily_max_jobs=self.q.usage_count())
        self.assertRegex(self.entry()[0]["next"],r"^Waits for an AI run, free (tomorrow )?at about [0-2][0-9]:[0-5][0-9]\. Then press Continue now, or wait for the next daily run$")
        # A run from just now frees up a day later, never "today at this same time".
        self.assertIn("tomorrow",self.entry()[0]["next"])
        self.cfg = replace(self.cfg,daily_max_jobs=50)
        self.assertEqual(self.entry()[0]["next"],"Next up")
        self.q.control("base_checks:fixture",json.dumps({**autonomy._known(self.q,self.project),"failing":["style"]}))
        self.assertIn("main branch passes style",self.entry()[0]["next"])
        self.q.control("base_checks:fixture","")
        autonomy.set_editing(self.q,self.project,["core.py"])
        self.assertEqual(self.entry()[0]["next"],"Waits while someone is editing its files")
        autonomy.set_editing(self.q,self.project,[])
        self.q.pause("x",recovery=True)
        self.assertEqual(self.entry()[0]["next"],"Waits until an interrupted step has been checked")

    def test_the_plan_that_is_left_and_the_reason_for_a_stop_are_shown(self):
        from kikiops import usage
        reset = time.time()+3600;ready = ProviderPolicy(True,True,True)
        self.cfg = replace(self.cfg,providers={"codex":ready,"claude":ready})
        view = lambda:json.loads(json.dumps(project_view(handle(self.cfg,self.project,{"action":"status","selected":0}),live=True)))["session"]
        self.assertEqual(view()["plans"],[{"provider":"codex","left":None,"resets":None},{"provider":"claude","left":None,"resets":None}])
        usage.store(self.q,"codex",[{"used":20,"minutes":300,"resets":reset},{"used":94.5,"minutes":10080,"resets":reset+60}])
        shown = view()
        self.assertEqual(shown["plans"][0],{"provider":"codex","left":5,"resets":reset+60})
        self.assertRegex(shown["idle"],r"^Waits for AI usage\. Codex has 5% left and resets .*\. Any run needs 10%$")
        usage.store(self.q,"claude",[{"used":10,"minutes":300,"resets":reset}])
        self.assertEqual(view()["idle"],"")

    def test_a_weakness_in_a_file_kikiops_may_not_change_waits_for_the_owner_who_cannot_approve_it(self):
        (self.repo/"token_check.py").write_text("ok = True\n");self.git("add",".");self.git("commit","-qm","Protected file")
        self.project = replace(self.project,roles=("security","reviewer"));self.cfg = replace(self.cfg,projects={"fixture":self.project})
        self.found = [candidate(title="Expired sessions are still accepted",risk="HIGH",paths=["token_check.py","test_core.py"],evidence={**candidate()["evidence"],"reproduction":"RECIPE"})]
        self.work();alert, = self.status()["alerts"];view = self.status(alert["id"],alert["review_id"]);owner = view["owner"]
        self.assertTrue(owner["by_hand"]);self.assertEqual(owner["report"]["summary"],"KikiOps cannot fix this itself, because it may not change these files: token_check.py")
        self.assertNotIn("RECIPE",json.dumps(view)+autonomy.markdown(self.q))
        self.assertFalse(self.decide(owner,"approve"))
        with self.assertRaises(ValueError):autonomy.decide(self.q,self.project,owner["finding"],True)
        self.assertEqual(self.findings()[0]["status"],"owner")
        self.assertTrue(self.decide(owner,"drop"));self.work()
        self.assertEqual((self.findings()[0]["status"],self.calls),("dropped",["discovery"]))
        self.assertTrue(any("You will handle this yourself" in text for text in self.log()))

    def test_a_switched_off_category_says_so_and_offers_no_button(self):
        self.failed_once();self.project = replace(self.project,roles=("performance","reviewer"));self.cfg = replace(self.cfg,projects={"fixture":self.project})
        row,view = self.entry()
        self.assertEqual((row["next"],view["review"]["action"]),("This category is switched off",None))

    def test_other_categories_still_set_aside_what_kikiops_may_not_change(self):
        (self.repo/"token_check.py").write_text("ok = True\n");self.git("add",".");self.git("commit","-qm","Protected file")
        self.found = [candidate(paths=["token_check.py","test_core.py"])];self.work()
        self.assertEqual(self.findings()[0]["status"],"dropped")

    def test_the_menu_sends_a_choice_to_the_queue_even_while_a_session_runs(self):
        from kikiops.store import controller_lock
        self.project = replace(self.project,roles=("correctness","security","reviewer"));self.cfg = replace(self.cfg,projects={"fixture":self.project})
        view = lambda:json.loads(json.dumps(project_view(handle(self.cfg,self.project,{"action":"status","selected":0}),live=True)))["session"]["search"]
        shown = view();self.assertEqual((shown["next"],shown["chosen"]),(["correctness","src"],None))
        ask = lambda **changes:handle(self.cfg,self.project,{"action":"search","role":"security","area":"src","revision":shown["revision"],**changes})
        self.assertFalse(ask(revision="0"*64));self.assertFalse(ask(area="else"))
        with controller_lock(self.q.state):self.assertTrue(ask())
        self.assertEqual(view()["chosen"],["security","src"]);self.assertEqual(self.calls,[])
        # The page was read before this choice, so it may not change it any more.
        self.assertFalse(ask(role="",area=""))

    def test_the_free_time_is_when_a_run_can_really_be_claimed(self):
        self.work()
        limit = self.q.usage_count()
        free = self.q.allowance_free_at("usage",limit)
        self.assertGreaterEqual(self.q.usage_count(free-1),limit)
        self.assertLess(self.q.usage_count(free),limit)
        self.assertIsNone(self.q.allowance_free_at("usage",limit+1))

    def test_a_fix_in_progress_says_its_next_step(self):
        self.work()
        self.assertEqual(self.entry()[0]["next"],"The Mac opens its pull request next")
        self.publish()
        self.assertEqual(self.entry()[0]["next"],"The Mac checks next whether it can be merged")
        self.q.db.execute("UPDATE tasks SET status='ready' WHERE json_extract(payload,'$.kind')='proposal_review'")
        full,self.cfg = self.cfg,replace(self.cfg,daily_max_jobs=self.q.usage_count())
        self.assertRegex(self.entry()[0]["next"],r"free .*\. Then press Start KikiOps, or wait for the next daily run$")
        self.cfg = full;self.q.db.execute("UPDATE tasks SET status='complete' WHERE json_extract(payload,'$.kind')='proposal_review'")
        self.observed()
        self.assertEqual(self.entry()[0]["next"],"Next up: its checks")
        self.work()
        self.assertEqual(self.entry()[0]["next"],"Approved. The Mac merges it next")

    def test_continue_now_goes_first_without_the_next_cycle_and_changes_nothing_twice(self):
        self.failed_once()
        self.q.db.execute("UPDATE discovered_findings SET severity='P3'")
        self.git("commit","-qm","Unrelated","--allow-empty")
        self.found = []
        self.work()
        self.assertEqual(self.calls.count("author"),1)
        view = self.entry()[1]
        self.assertEqual(view["review"]["action"]["action"],"continue")
        self.assertFalse(self.press(view,revision="0"*64))
        self.assertTrue(self.press(view));log = self.log()
        self.assertTrue(self.press(view));self.assertEqual(self.log(),log)
        self.set_rules(max_open_fixes=1)
        self.work()
        row, = self.findings()
        self.assertEqual((row["status"],row["attempts"],self.calls.count("author")),("fixing",1,2))
        self.assertEqual(self.q.control("first:fixture"),"0")

    def test_continue_now_never_passes_a_limit(self):
        self.failed_once()
        self.assertTrue(self.press(self.entry()[1]))
        self.cfg = replace(self.cfg,daily_max_jobs=self.q.usage_count())
        self.work()
        self.assertEqual(self.calls.count("author"),1)
        self.setUp();self.failed_once()
        self.assertTrue(self.press(self.entry()[1]))
        with patch.object(autonomy,"_fix_hold",return_value="Waits for another fix to finish"):
            self.work()
            self.assertEqual(self.entry()[0]["next"],"Waits for another fix to finish")
        self.assertEqual(self.calls.count("author"),1)

    def test_try_again_gives_only_what_was_tried_fresh_attempts(self):
        self.fix = {**FIX,"core.py":"value = 3\n"}
        self.work();self.next_day();self.work()
        self.assertEqual((self.findings()[0]["status"],self.calls.count("author")),("dropped",2))
        view = self.entry()[1]
        self.assertEqual(view["review"]["action"]["action"],"retry")
        self.fix = FIX
        self.assertTrue(self.press(view))
        self.assertFalse(self.press(view))
        self.assertEqual((self.findings()[0]["status"],self.findings()[0]["attempts"]),("open",0))
        self.work()
        self.assertEqual((self.findings()[0]["status"],self.calls.count("author")),("fixing",3))
        # What a rule or the owner refused was never tried and is not offered.
        self.setUp()
        self.decide(self.held(),"drop")
        view = self.entry()[1]
        self.assertIsNone(view["review"]["action"])
        self.assertFalse(autonomy.put_first(self.q,self.project,1,again=True))

    def test_check_and_continue_acknowledges_only_when_nothing_is_left(self):
        from kikiops import controller
        import os
        state = str(self.cfg.state.resolve());me = os.getuid()
        for processes,left,said in (("",False,None),(f"7 {me} /usr/bin/git -C {state}/corrections/a/objects.git fsck",False,"a Git process"),(f"7 {me} /usr/bin/codex exec -",False,"an agent"),
                (f"7 {me} node /opt/bin/claude --print",False,"an agent"),("",True,"a container"),("",ValueError("no engine"),"the engine does not answer"),
                (f"7 {me} git -C /somewhere/else status\n8 {me+1} /usr/bin/codex exec",False,None)):
            with self.subTest(processes=processes,left=left):
                self.setUp()
                with self.boot("first"):
                    self.crash("check");self.work()
                self.assertEqual(self.q.control("recovery_pending"),"1")
                with self.boot("first",left), patch.object(controller.subprocess,"run",return_value=Mock(stdout=processes.replace(state,str(self.cfg.state.resolve())))) as listed:
                    answer = handle(self.cfg,self.project,{"action":"recover"})
                # Without it, ps may cut off the path that shows whose process it is.
                self.assertIn("-ww",listed.call_args.args[0])
                markers = list((self.q.state/"validation").glob("active*.json"))
                if said:
                    self.assertIn(said,answer);self.assertEqual((self.q.control("recovery_pending"),len(markers)),("1",1))
                else:
                    self.assertIs(answer,True);self.assertEqual((self.q.control("recovery_pending"),markers),("0",[]))
        from kikiops.store import controller_lock
        with controller_lock(self.cfg.state), self.assertRaises(RuntimeError):handle(self.cfg,self.project,{"action":"recover"})

    def test_a_session_start_waits_out_a_short_look_at_the_lock(self):
        from kikiops.store import controller_lock
        held,release = threading.Event(),threading.Event()
        def look():
            with controller_lock(self.cfg.state):held.set();release.wait(5)
        looking = threading.Thread(target=look);looking.start();held.wait(5)
        self.assertTrue(autopilot.session_running(self.cfg))
        threading.Timer(0.3,release.set).start()
        self.work()
        looking.join(5)
        self.assertIn("discovery",self.calls)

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

    def test_start_and_the_buttons_end_an_ordinary_pause_but_never_a_recovery(self):
        import time
        self.failed_once()
        def buttons():
            yield lambda:handle(self.cfg,self.project,{"action":"start"})
            yield lambda:self.press(self.entry()[1])
            self.q.db.execute("UPDATE discovered_findings SET status='dropped',attempts=2")
            yield lambda:self.press(self.entry()[1])
        for press in buttons():
            # Already continued by itself once in this cycle, then paused again.
            self.q.control("autonomy_resumed",str(time.time()));self.q.pause("Usage limit")
            self.assertTrue(press())
            self.assertEqual(self.q.control("paused"),"0")
        self.q.pause("x",recovery=True)
        self.assertTrue(self.press(self.entry()[1]))
        self.assertEqual([self.q.control(k) for k in ("paused","recovery_pending")],["1","1"])

    def test_a_finding_blocked_by_a_fix_to_the_same_files_says_so(self):
        self.final = {"decision":"checks_needed","findings":["The device build did not run"]}
        self.work();self.publish();self.observed();self.work()
        for number,paths in ((2,["core.py","test_core.py"]),(3,["other.py","test_other.py"])):
            data = {**self.findings()[0]["data"],"title":f"Finding {number}","paths":paths,"regression_paths":paths[1:]}
            self.q.db.execute("""INSERT INTO discovered_findings(project,source_task,role,digest,title,severity,data,status,note,attempts,created,updated)
                SELECT project,source_task,role,?,?,severity,?,'open','',0,created,updated FROM discovered_findings WHERE id=1""",(str(number),data["title"],json.dumps(data)))
        self.next_day()
        self.assertEqual(self.entry("Finding 2")[0]["next"],"Waits for another fix to the same files")
        # The queue goes on to the next one, and so does the text.
        self.assertEqual(self.entry("Finding 3")[0]["next"],"Next up")

    def test_try_again_is_offered_for_a_right_fix_that_lacked_checks_but_not_for_work_taken_over(self):
        self.failed_once();self.next_day();self.work();self.publish();self.github.closed = True
        autopilot.observe_candidate(self.broker(),self.fetch,sleep=lambda _:None);self.work()
        self.assertEqual((self.findings()[0]["status"],self.findings()[0]["attempts"]),("dropped",1))
        self.assertIsNone(self.entry()[1]["review"]["action"])
        self.setUp()
        self.final = {"decision":"checks_needed","findings":["The device build did not run"]}
        self.work();self.publish();self.observed();self.work()
        self.q.db.execute("UPDATE correction_continuations SET updated=updated-7*86400")
        self.work()
        self.assertEqual((self.findings()[0]["status"],self.findings()[0]["attempts"]),("dropped",0))
        view = self.entry()[1]
        self.assertEqual(view["review"]["action"]["action"],"retry")
        self.assertTrue(self.press(view))
        self.assertEqual(self.findings()[0]["status"],"open")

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

    def test_a_stop_during_start_or_continue_wins(self):
        view = self.view()
        def call(action, **fields):
            view.stop.set()
            return True
        view.call = call
        with patch.object(autopilot,"run") as run, patch("kikiops.dashboard_host.subprocess.Popen"):
            for press in (lambda:view.command("start"),lambda:view.decide(1,"continue","x",""),lambda:view.decide(1,"retry","x","")):
                self.assertTrue(press());view.worker.join(5)
                run.assert_not_called()
            # An earlier Stop does not hold up a later Continue.
            view.call = lambda *a,**k:True
            run.return_value = {"status":"finished"}
            view.decide(1,"continue","x","");view.worker.join(5)
            run.assert_called_once()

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
        view.commands,view.worker = threading.RLock(),None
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
        self.assertFalse(view.decide(2,"continue","y",""))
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
        view.stop.clear();view.start.reset_mock()
        view.call.return_value = "Still running: a container."
        self.assertEqual(view.command("recover"),"Still running: a container.")
        view.start.assert_not_called()
        view.call.return_value = True
        self.assertTrue(view.command("recover"))
        view.start.assert_called_once_with()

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
                host.decide.return_value = "Still running: a container."
                self.assertEqual(request(local),409)
                host.decide.reset_mock(return_value=True)
                self.assertEqual(request(local),202)
                host.decide.assert_called_once_with(1,"drop",revision="1"*64,feedback="")
                def search(origin=local, token=token, **changes):
                    c = http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=2)
                    try:
                        c.request("POST","/api/search",json.dumps({"role":"security","area":"src","revision":"1"*64,**changes}),
                                  {"Authorization":"Bearer "+token,"Content-Type":"application/json",**({"Origin":origin} if origin else {})})
                        return c.getresponse().status
                    finally:c.close()
                self.assertEqual([search(None),search("http://example.invalid"),search(token="wrong"),search(feedback=""),search(role=["x"]),search(revision="1")],[403,403,401,400,400,400])
                host.search.assert_not_called()
                host.search.return_value = True
                self.assertEqual(search(),202);host.search.assert_called_once_with(role="security",area="src",revision="1"*64)
                host.search.return_value = False
                self.assertEqual(search(),409)
            finally:
                server.shutdown()
                thread.join(timeout=2)
