"""Real local HTTP checks, with synthetic data only. No external requests."""
import http.client
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from kikiops.dashboard_security import make_server, serve_dashboard

PAGE=(Path(__file__).resolve().parent.parent/"kikiops"/"dashboard.html").read_bytes()


class DashboardSecurityTests(unittest.TestCase):
    def setUp(self):
        self.calls=0
        def status():
            self.calls+=1
            return {"items":["synthetic private fixture"]}
        self.server,self.token=make_server(PAGE,status,0)
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={"poll_interval":0.01},daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)

    def request(self,path="/api/status",headers=None,method="GET"):
        c=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=3)
        try:
            c.request(method,path,headers=headers or {})
            r=c.getresponse()
            return r.status,dict(r.getheaders()),r.read()
        finally:c.close()

    def auth(self):
        return {"Authorization":"Bearer "+self.token}

    def test_without_token_does_not_read_state(self):
        self.assertEqual(self.request()[0],401)
        self.assertEqual(self.request(headers={"Authorization":"Bearer wrong"})[0],401)
        self.assertEqual(self.calls,0)

    def test_correct_token_only_private_read(self):
        status,headers,body=self.request(headers=self.auth())
        self.assertEqual(status,200)
        self.assertEqual(json.loads(body),{"items":["synthetic private fixture"]})
        self.assertEqual(self.calls,1)
        self.assertEqual(headers["Cache-Control"],"no-store")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"],"same-origin")
        self.assertNotIn("Access-Control-Allow-Origin",headers)
        self.assertNotIn("Set-Cookie",headers)

    def test_untrusted_host_origin_and_site_denied_even_with_token(self):
        for extra in ({"Host":"example.invalid"},{"Origin":"http://example.invalid"},
                      {"Sec-Fetch-Site":"cross-site"},{"Sec-Fetch-Site":"same-site"},
                      {"Origin":"null"}):
            self.assertEqual(self.request(headers=self.auth()|extra)[0],403)
        self.assertEqual(self.calls,0)

    def test_token_in_url_and_mutation_do_not_read(self):
        self.assertEqual(self.request("/api/status?token="+self.token)[0],404)
        for method in ("POST","DELETE","PUT","OPTIONS","PATCH","HEAD"):
            self.assertEqual(self.request(method=method,headers=self.auth())[0],405)
        self.assertEqual(self.calls,0)

    def test_public_shell_contains_no_token_and_has_hashed_csp(self):
        status,headers,body=self.request("/")
        self.assertEqual(status,200)
        self.assertNotIn(self.token.encode(),body)
        self.assertNotIn("synthetic private fixture",body.decode())
        self.assertNotIn("unsafe-inline",headers["Content-Security-Policy"])
        for value in ("script-src 'sha256-","style-src 'sha256-","form-action 'none'","frame-ancestors 'none'"):
            self.assertIn(value,headers["Content-Security-Policy"])
        self.assertEqual(self.calls,0)

    def test_fresh_server_token_is_distinct(self):
        second,token=make_server(PAGE,lambda:{},0)
        try:self.assertNotEqual(self.token,token)
        finally:second.server_close()

    def test_noninteractive_server_refused_before_binding(self):
        with patch("kikiops.dashboard_security.sys.stdout.isatty",return_value=False):
            with self.assertRaises(ValueError):serve_dashboard(PAGE,lambda:{},0,"test")

    def test_private_errors_not_exposed(self):
        def failing():raise RuntimeError("synthetic confidential detail")
        server,token=make_server(PAGE,failing,0)
        thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":0.01},daemon=True);thread.start()
        try:
            c=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            try:
                c.request("GET","/api/status",headers={"Authorization":"Bearer "+token})
                r=c.getresponse();self.assertEqual(r.status,503)
                self.assertNotIn(b"synthetic confidential detail",r.read())
            finally:c.close()
        finally:server.shutdown();server.server_close();thread.join(timeout=2)


class MinimizedViewTest(unittest.TestCase):
    def test_dashboard_omits_sensitive_queue_columns(self):
        from tempfile import TemporaryDirectory
        from kikiops.store import Queue
        from kikiops.dashboard import dashboard_status
        with TemporaryDirectory() as d:
            root=Path(d)/"state";q=Queue(root)
            try:
                task,_=q.enqueue("sample","reviewer","synthetic-dedupe","P1","Review fixture",
                                 {"private":"synthetic private payload"})
                q.db.execute("UPDATE tasks SET result=? WHERE id=?",
                             (json.dumps({"private":"synthetic private report"}),task))
                q.event("reviewed","synthetic private event message",task)
                q.control("pause_reason","synthetic private reason")
                q.control("paused","1")
            finally:q.close()
            view=dashboard_status(root)
            self.assertTrue(view["paused"])
            self.assertTrue(view["tasks"][0]["has_report"])
            self.assertEqual(set(view["tasks"][0]),{"id","project","role","severity","title","status","has_report"})
            self.assertEqual(set(view["events"][0]),{"id","task_id","kind","created"})
            self.assertNotIn("synthetic private",json.dumps(view))

    def test_integration_view_is_optional_bounded_and_minimized(self):
        from tempfile import TemporaryDirectory
        from kikiops.store import Queue
        from kikiops.dashboard import dashboard_status
        from kikiops.config import Project, ROLES
        from kikiops import merge_train as train
        with TemporaryDirectory() as d:
            root=Path(d)/"state";q=Queue(root)
            try:
                self.assertEqual(dashboard_status(root)["integration_train"],{"entries":[],"truncated":False})
                self.assertIsNone(q.db.execute("SELECT 1 FROM sqlite_master WHERE name='merge_train'").fetchone())
                q.db.executescript(train.SCHEMA)
                p=Project("sample",Path("/fixture/repo"),"example/example","main",ROLES)
                head,base="b"*40,"c"*40
                def observe(*_):return {"state":"OPEN","head":head,"base":base,"reported_pr_base":base}
                for n,priority in ((1,"P2"),(2,"P1"),(3,"P3")):
                    train.enqueue(q,p,n,head,priority,preflight_acknowledged=True,observer=observe)
                ticket=train.reserve(q,p,observer=observe)["ticket"]
                abandoned=train.list_train(q,p)["entries"][-1]
                train.release(q,p,abandoned["id"],abandoned["revision"],"withdrawn")
                view=dashboard_status(root)["integration_train"]
                self.assertEqual([(t["pr"],t["status"]) for t in view["entries"]],[(2,"reserved"),(1,"queued")])
                self.assertEqual(set(view["entries"][0]),{"id","repository","target","pr","severity","status","updated"})
                self.assertEqual(view["entries"][0]["id"],ticket["id"])
                self.assertNotIn(head,json.dumps(view));self.assertNotIn(base,json.dumps(view))
                # The dashboard may bound the view but must not imply it is complete.
                q.db.executemany("""INSERT INTO merge_train(repository,target,pr,head,base,severity,rank,status,created,updated)
                    VALUES('example/example','main',?,?,?,'P3',3,'queued',1,1)""",[(n,head,base) for n in range(4,205)])
                bounded=dashboard_status(root)["integration_train"]
                self.assertTrue(bounded["truncated"]);self.assertEqual(len(bounded["entries"]),200)
                self.assertEqual(bounded["entries"][0]["id"],ticket["id"])
            finally:q.close()


class PrivateConfigTests(unittest.TestCase):
    def test_config_mode_symlink_and_managed_repo_exclusion(self):
        from tempfile import TemporaryDirectory
        from kikiops.config import load
        with TemporaryDirectory() as d:
            root=Path(d);repo=root/"repo";repo.mkdir()
            raw={"state":str(root/"state"),"projects":[{"name":"sample","path":str(repo)}]}
            path=root/"config.json";path.write_text(json.dumps(raw));path.chmod(0o644)
            with self.assertRaises(ValueError):load(path)
            path.chmod(0o600)
            # The loader returns canonical paths even when TMPDIR uses an alias.
            self.assertEqual(load(path).projects["sample"].path,repo.resolve())
            link=root/"link.json";link.symlink_to(path)
            with self.assertRaises(ValueError):load(link)
            tracked=repo/"config.json";tracked.write_text(json.dumps(raw));tracked.chmod(0o600)
            with self.assertRaises(ValueError):load(tracked)

    def test_custom_skill_must_be_private_and_regular(self):
        from tempfile import TemporaryDirectory
        from kikiops.config import load
        with TemporaryDirectory() as d:
            root=Path(d);skills=root/"skills";skills.mkdir()
            raw={"state":str(root/"state"),"include_generic_skills":{"reviewer":"generic.md"},
                 "generic_skills_reviewed":True}
            path=root/"config.json";path.write_text(json.dumps(raw));path.chmod(0o600)
            skill=skills/"generic.md";skill.write_text("Synthetic generic skill");skill.chmod(0o644)
            with self.assertRaises(ValueError):load(path)
            skill.chmod(0o600)
            self.assertEqual(load(path).extra_skills["reviewer"],"Synthetic generic skill")
            other=skills/"other.md";skill.rename(other);skill.symlink_to(other)
            with self.assertRaises(ValueError):load(path)
