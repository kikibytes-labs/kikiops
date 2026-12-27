"""Offline provider routing and real subprocess fixture tests. No models contacted."""
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from kikiops.config import (Config, Project, ProviderPolicy, ROLES, load,
                            provider_for, provider_authorized, live_providers_authorized)
from kikiops.controller import drain
from kikiops.providers import AgentMayRun, Pause, CLAUDE_FLAGS, codex_usage, invoke_claude, resolve_adapter, bounded_exchange, terminate
from kikiops.runner import git, run_analysis, snapshot
from kikiops.store import Queue

CLAUDE_FIXTURE='''
import hashlib,json,os,pathlib,sys
path=pathlib.Path(__file__).parent
args=sys.argv[1:]
mode=path.joinpath("claude-mode").read_text()
assert "ANTHROPIC_API_KEY" not in os.environ
assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
assert "ANTHROPIC_BASE_URL" not in os.environ
assert "CLAUDE_CONFIG_DIR" not in os.environ
assert "GH_TOKEN" not in os.environ
assert os.environ["CLAUDE_CODE_MAX_RETRIES"]=="0"
if args==["--help"]:
    visible=FLAGS if mode!="missing-flags" else ["--print"]
    if mode in ("hidden-turns","unknown-turns"):visible=[f for f in visible if f!="--max-turns"]
    print(" ".join(visible));sys.exit(0)
if args==["--max-turns","kikiops-invalid"]:
    print("error: option '--max-turns <turns>' argument 'kikiops-invalid' is invalid. must be a number" if mode=="hidden-turns" else "error: unknown option '--max-turns'",file=sys.stderr)
    sys.exit(1)
if args==["auth","status"]:
    auth={"loggedIn":True,"authMethod":"claude.ai","apiProvider":"firstParty","subscriptionType":"pro"}
    if mode=="api-key":auth["authMethod"]="api_key"
    if mode=="console":auth["subscriptionType"]=None
    if mode=="third-party":auth["apiProvider"]="bedrock"
    if mode=="unknown-plan":auth["subscriptionType"]="unknown"
    print(json.dumps(auth));sys.exit(0)
path.joinpath("claude-called").touch()
if mode in ("pinned","wrong-model","missing-model"):
    assert args[args.index("--model")+1]=="claude-opus-5-6"
    assert os.environ["CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK"]=="1"
    assert os.environ["CLAUDE_CODE_DISABLE_FAST_MODE"]=="1"
    settings=json.loads(args[args.index("--settings")+1])
    assert settings["switchModelsOnFlag"] is False and settings["fallbackModel"]==[]
    path.joinpath("selected-model").write_text(args[args.index("--model")+1])
assert "--restricted" in args and "--bare" not in args
assert "--dangerously-skip-permissions" not in args
assert args[args.index("--tools")+1]=="Read,Glob,Grep"
assert args[args.index("--allowedTools")+1]=="Read,Glob,Grep"
assert args[args.index("--disallowedTools")+1]=="mcp__*"
assert json.loads(args[args.index("--mcp-config")+1])=={"mcpServers":{}}
assert args[args.index("--permission-mode")+1]=="dontAsk"
assert json.loads(args[args.index("--settings")+1])=={"disableAllHooks":True,"switchModelsOnFlag":False,"fallbackModel":[],"fastMode":False}
assert args[args.index("--max-turns")+1]=="4"
assert "--no-session-persistence" in args and "--no-chrome" in args and "--strict-mcp-config" in args
assert pathlib.Path.cwd().name=="source"
assert pathlib.Path("sample.py").is_file()
assert not pathlib.Path(".git").exists()
prompt=sys.stdin.read()
assert "Synthetic task" in prompt
assert not any("Synthetic task" in x for x in args)
report=path.joinpath("claude-usage")
if report.exists():
    for info in json.loads(report.read_text()):
        print(json.dumps({"type":"rate_limit_event","rate_limit_info":info,"uuid":"synthetic-private-id","session_id":"synthetic-private-session"}))
if mode=="quota":sys.exit(1)
result={"summary":"Claude fixture only","risk":"UNKNOWN","status":"complete","findings":[],"evidence":[],"next_step":"No actual review"}
schema=json.loads(args[args.index("--json-schema")+1])
if "changes" in schema["properties"]:
    original=pathlib.Path("sample.py").read_text()
    result={"summary":"Synthetic scoped proposal","evidence":[],"changes":[
        {"path":"sample.py","original_sha256":hashlib.sha256(original.encode()).hexdigest(),
         "replacement":original+"# Fixture comment\\n"}]}
if mode=="invalid-risk":result["risk"]="SAFE"
envelope={"type":"result","subtype":"success","is_error":False,"structured_output":result,
          "session_id":"synthetic-private-session","result":"synthetic-private-raw-text"}
if mode in ("pinned","wrong-model"):
    envelope["modelUsage"]={"claude-opus-5-6" if mode=="pinned" else "claude-sonnet-5-5":{"inputTokens":1,"outputTokens":1}}
if mode=="error-envelope":envelope["is_error"]=True
if mode=="missing-output":envelope.pop("structured_output")
print(json.dumps(envelope))
'''
SANDBOX_FIXTURE='''
if sys.argv[1:2]==["sandbox"]:
    import errno,os,time
    fixture=pathlib.Path(__file__).parent
    fixture.joinpath("sandbox-called").touch()
    modefile=fixture/"sandbox-mode"
    mode=modefile.read_text() if modefile.exists() else "healthy"
    assert sys.argv[sys.argv.index("--permission-profile")+1]==":read-only"
    assert "--include-managed-config" in sys.argv
    assert pathlib.Path(os.environ["CODEX_HOME"]).is_dir()
    assert not pathlib.Path(os.environ["CODEX_HOME"],"config.toml").exists()
    if mode=="failed":sys.exit(1)
    if mode=="wrong-output":print("unexpected");sys.exit(0)
    if mode=="timeout":time.sleep(30)
    if mode=="oversized":print("x"*100000);sys.exit(0)
    command=sys.argv[sys.argv.index("--")+1:]
    assert command[1:5]==["-I","-S","-B","-c"]
    code=command[5];sys.argv=["probe",*command[6:]]
    probe_roots=sys.argv[1:3]
    # Execute the real fixed probe under synthetic denied-open behavior. This
    # validates the protocol, not the host's OS sandbox implementation.
    def deny_write(event,args):
        if event=="open" and isinstance(args[0],str) and any(args[0].startswith(p+os.sep) for p in probe_roots):
            if mode=="outside-writable" and args[0].startswith(probe_roots[1]+os.sep):return
            if mode=="creation-allowed" and args[2]&os.O_CREAT:return
            if mode=="no-read" or args[2]&(os.O_WRONLY|os.O_RDWR|os.O_CREAT):
                if mode=="no-space":raise OSError(errno.ENOSPC,"synthetic full volume")
                raise PermissionError(errno.EACCES,"synthetic denial")
    if mode!="writable":sys.addaudithook(deny_write)
    exec(compile(code,"<synthetic-sandbox-probe>","exec"))
    sys.exit(0)
'''
CODEX_FIXTURE='''
import json,pathlib,sys
'''+SANDBOX_FIXTURE+'''
if sys.argv[1:3]==["login","status"]:
    pathlib.Path(__file__).with_name("codex-auth-called").touch()
    print("Logged in using ChatGPT");sys.exit(0)
if sys.argv[1:]==["app-server"]:
    # Recorded protocol: one JSON object per line, and it stays open after the answer.
    reply=pathlib.Path(__file__).with_name("codex-usage").read_text()
    hello=json.loads(sys.stdin.readline())
    if reply=="ends":sys.exit(1)
    assert hello["method"]=="initialize" and set(hello["params"]["clientInfo"])=={"name","title","version"}
    print(json.dumps({"id":hello["id"],"result":{"userAgent":"synthetic"}}),flush=True)
    ready,ask=json.loads(sys.stdin.readline()),json.loads(sys.stdin.readline())
    assert ready["method"]=="initialized" and "id" not in ready and ask["method"]=="account/rateLimits/read"
    print(json.dumps({"method":"synthetic/notification","params":{}}),flush=True)
    print(json.dumps({"id":ask["id"],**json.loads(reply)}),flush=True)
    sys.stdin.read();sys.exit(0)
pathlib.Path(__file__).with_name("codex-called").touch()
args=sys.argv
prompt=sys.stdin.read()
pathlib.Path(args[args.index("--output-last-message")+1]).write_text(json.dumps(
    {"summary":"Codex fixture only","risk":"UNKNOWN","status":"complete","findings":[],"evidence":[],"next_step":"No actual review"}))
'''

class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        subprocess.run(["git","init","-q","-b","main",str(self.repo)],check=True)
        (self.repo/"sample.py").write_text("def fixture():\n    return True\n")
        subprocess.run(["git","-C",str(self.repo),"add","."],check=True)
        subprocess.run(["git","-C",str(self.repo),"-c","user.name=Fixture","-c","user.email=fixture@example.invalid",
                        "commit","-qm","fixture"],check=True)
        self.head=git(self.repo,"rev-parse","HEAD").decode().strip()
        self.q=Queue(self.root/"state")
        self.bin=self.root/"bin";self.bin.mkdir()
        for name,code in (("claude","FLAGS="+repr(CLAUDE_FLAGS)+"\n"+CLAUDE_FIXTURE),("codex",CODEX_FIXTURE)):
            p=self.bin/name;p.write_text("#!"+sys.executable+"\n"+code);p.chmod(0o700)
        self.mode("success")
        self.env=patch.dict(os.environ,{"PATH":str(self.bin)+":"+os.environ["PATH"],
                            "ANTHROPIC_API_KEY":"synthetic","CLAUDE_CODE_OAUTH_TOKEN":"synthetic",
                            "ANTHROPIC_BASE_URL":"synthetic","CLAUDE_CONFIG_DIR":"synthetic","GH_TOKEN":"synthetic"})
        self.env.start()
        self.project=Project("fixture",self.repo,None,"main",("reviewer","correctness","maintenance"),
                             role_providers={"correctness":"claude"})
        self.cfg=Config(self.q.state,{"fixture":self.project},5,20,5,True,{},True,5,
                        providers={"claude":ProviderPolicy(True,True,True,4)})

    def tearDown(self):
        self.doCleanups()
        self.env.stop();self.q.close();self.temp.cleanup()

    def mode(self,mode):
        (self.bin/"claude-mode").write_text(mode)

    def enqueue(self,role,key):
        return self.q.enqueue("fixture",role,key,"P1","Synthetic task",{"kind":"manual","head":self.head})[0]

    def test_mixed_roles_use_selected_providers_and_share_durable_dispatch_cap(self):
        self.enqueue("correctness","claude");self.enqueue("reviewer","codex")
        self.assertEqual(drain(self.q,self.cfg,lambda task:run_analysis(task,self.cfg),live=True),(2,"queue exhausted"))
        self.assertEqual(self.q.usage_count(),2)
        self.assertTrue((self.bin/"claude-called").exists());self.assertTrue((self.bin/"codex-called").exists())
        reports=[json.loads(r["result"]) for r in self.q.db.execute("SELECT result FROM tasks ORDER BY id")]
        self.assertEqual([r["summary"] for r in reports],["Claude fixture only","Codex fixture only"])
        self.assertNotIn("synthetic-private",json.dumps(reports))
        self.assertEqual([r[0] for r in self.q.db.execute("SELECT message FROM events WHERE kind='provider_selected' ORDER BY id")],["claude","codex"])

    def test_claude_requires_its_own_all_three_approvals(self):
        self.assertTrue(provider_authorized(self.cfg,"codex"))
        for policy in (None,ProviderPolicy(True,False,True),ProviderPolicy(True,True,False),ProviderPolicy(False,True,True)):
            cfg=replace(self.cfg,providers={} if policy is None else {"claude":policy})
            self.assertFalse(provider_authorized(cfg,"claude"))
            self.assertFalse(live_providers_authorized(cfg))
        self.enqueue("correctness","denied")
        with self.assertRaises(Pause):run_analysis(self.q.claim(),replace(self.cfg,providers={}))
        self.assertFalse((self.bin/"claude-called").exists())
        self.assertFalse((self.bin/"codex-called").exists())

    def test_incompatible_cli_or_unverifiable_auth_never_invokes_model(self):
        for mode in ("missing-flags","api-key","console","third-party","unknown-plan"):
            with self.subTest(mode=mode):
                self.mode(mode)
                self.enqueue("correctness",mode)
                with self.assertRaises(Pause):run_analysis(self.q.claim(),self.cfg)
                self.assertFalse((self.bin/"claude-called").exists())
                self.assertFalse((self.bin/"codex-called").exists())

    def test_codex_sandbox_health_blocks_before_auth_or_dispatch(self):
        for mode in ("failed","wrong-output","writable","creation-allowed","outside-writable","no-read","no-space","oversized","timeout"):
            with self.subTest(mode=mode):
                (self.bin/"sandbox-mode").write_text(mode)
                self.enqueue("reviewer",mode)
                with patch("kikiops.providers.SANDBOX_TIMEOUT_SECONDS",1 if mode=="timeout" else 15):
                    with self.assertRaises(Pause):run_analysis(self.q.claim(),self.cfg)
                self.assertTrue((self.bin/"sandbox-called").exists())
                self.assertFalse((self.bin/"codex-auth-called").exists())
                self.assertFalse((self.bin/"codex-called").exists())
                self.assertFalse((self.bin/"claude-called").exists())

    def test_health_failure_pauses_and_keeps_reservation_after_restart(self):
        (self.bin/"sandbox-mode").write_text("failed")
        self.enqueue("reviewer","broken");self.enqueue("correctness","independent")
        self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(1,"paused"))
        self.q.close();self.q=Queue(self.cfg.state)
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(drain(self.q,self.cfg,lambda t:self.fail("unexpected retry"),live=True),(0,"paused"))
        self.assertFalse((self.bin/"codex-called").exists())
        self.assertFalse((self.bin/"claude-called").exists())

    def test_storage_and_snapshot_health_checked_for_both_adapters(self):
        from types import SimpleNamespace
        for provider in ("codex","claude"):
            with snapshot(self.project,self.head) as (root,tree):
                for blocked in (root,self.cfg.state):
                    def available(path):return SimpleNamespace(free=0 if path==blocked else 10**12)
                    with patch("kikiops.host_security.shutil.disk_usage",side_effect=available):
                        with self.assertRaises(Pause):
                            resolve_adapter(provider)(self.cfg,root,tree,{},"Synthetic task")
                tree.chmod(0o755)
                with self.assertRaises(Pause):
                    resolve_adapter(provider)(self.cfg,root,tree,{},"Synthetic task")
            self.assertFalse((self.bin/"sandbox-called").exists())
            self.assertFalse((self.bin/"codex-called").exists())
            self.assertFalse((self.bin/"claude-called").exists())

    def test_quota_stops_without_retry_or_fallback(self):
        self.mode("quota")
        self.enqueue("correctness","quota");self.enqueue("reviewer","other")
        self.assertEqual(drain(self.q,self.cfg,lambda task:run_analysis(task,self.cfg),live=True),(1,"paused"))
        self.assertTrue((self.bin/"claude-called").exists())
        self.assertFalse((self.bin/"codex-called").exists())
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1,"ready":1})

    def test_low_storage_pauses_without_spending_another_dispatch(self):
        from types import SimpleNamespace
        self.enqueue("reviewer","low-space");self.enqueue("correctness","later")
        with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=0)):
            self.assertEqual(drain(self.q,self.cfg,lambda t:run_analysis(t,self.cfg),live=True),(1,"paused"))
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1,"ready":1})
        self.assertFalse((self.bin/"sandbox-called").exists())
        self.assertFalse((self.bin/"codex-called").exists())
        self.assertFalse((self.bin/"claude-called").exists())

    def test_probe_success_and_failure_remove_canaries_before_model(self):
        from kikiops.providers import codex_sandbox_health
        for mode in ("healthy","writable","failed"):
            (self.bin/"sandbox-mode").write_text(mode)
            with snapshot(self.project,self.head) as (root,tree):
                contents={p.relative_to(tree):p.read_bytes() for p in tree.rglob("*") if p.is_file()}
                if mode=="healthy":codex_sandbox_health(root,tree)
                else:
                    with self.assertRaises(Pause):codex_sandbox_health(root,tree)
                self.assertEqual(list(root.iterdir()),[tree])
                self.assertEqual({p.relative_to(tree):p.read_bytes() for p in tree.rglob("*") if p.is_file()},contents)
            self.assertFalse(root.exists())

    def test_invalid_result_never_approves_or_falls_back(self):
        for mode,error in (("error-envelope",Pause),("missing-output",ValueError),("invalid-risk",ValueError)):
            self.mode(mode);self.enqueue("correctness",mode)
            with self.assertRaises(error):run_analysis(self.q.claim(),self.cfg)
        self.assertFalse((self.bin/"codex-called").exists())

    def test_private_config_selects_known_agents_only(self):
        cfg=self.root/"config.json"
        raw={"state":str(self.q.state),"live_analysis":True,"allow_existing_chatgpt_usage":True,
             "projects":[{"name":"fixture","path":str(self.repo),"roles":["reviewer","correctness"],
                          "role_providers":{"correctness":"claude"}}],
             "providers":{"claude":{"allow_existing_subscription":True,"paid_overage_disabled":True,
                                     "isolated_host_acknowledged":True,"max_turns":4}}}
        cfg.write_text(json.dumps(raw));cfg.chmod(0o600)
        loaded=load(cfg)
        self.assertEqual(provider_for(loaded.projects["fixture"],"reviewer"),"codex")
        self.assertEqual(provider_for(loaded.projects["fixture"],"correctness"),"claude")
        self.assertTrue(live_providers_authorized(loaded))
        raw["projects"][0]["role_providers"]["correctness"]="untrusted-shell"
        cfg.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(cfg)
        raw["projects"][0]["role_providers"]["correctness"]="claude"
        # Security is used only by a project that lists it.
        listed=raw["projects"][0].pop("roles");cfg.write_text(json.dumps(raw))
        self.assertEqual(load(cfg).projects["fixture"].roles,("reviewer","correctness","performance","maintenance"))
        raw["projects"][0]["roles"]=[*listed,"security"];raw["projects"][0]["role_providers"]["security"]="claude";cfg.write_text(json.dumps(raw))
        self.assertEqual(provider_for(load(cfg).projects["fixture"],"security"),"claude")
        raw["projects"][0]["roles"]=listed;del raw["projects"][0]["role_providers"]["security"]
        raw["daily_max_local_jobs"]=200;cfg.write_text(json.dumps(raw))
        self.assertEqual(load(cfg).daily_max_local_jobs,200)
        raw["daily_max_local_jobs"]=201;cfg.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(cfg)
        raw["daily_max_local_jobs"]=2
        raw["providers"]["claude"]["command"]="shell"
        cfg.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(cfg)
        with self.assertRaises(ValueError):resolve_adapter("untrusted-shell")

    def test_hidden_turn_limit_requires_real_local_parser_rejection(self):
        from kikiops.providers import claude_flags_available
        for mode,expected in (('hidden-turns',True),('unknown-turns',False)):
            self.mode(mode)
            self.assertEqual(claude_flags_available(cwd=self.root),expected)
            self.assertFalse((self.bin/'claude-called').exists())

    def test_exact_claude_model_policy_and_preview(self):
        from kikiops.config import provider_policies
        from kikiops.cli import main
        from contextlib import redirect_stdout
        import io
        policy=provider_policies({'claude':{'model':'claude-opus-5-6'}})['claude']
        self.assertEqual(policy.model,'claude-opus-5-6')
        self.assertFalse(policy.allow_existing_subscription)
        for model in ('opus','default','--unsafe','claude-opus-5-6; shell','claude-opus-5-6[1m]',True,{}):
            with self.subTest(model=model),self.assertRaises(ValueError):
                provider_policies({'claude':{'model':model}})
        with self.assertRaises(ValueError):provider_policies({'codex':{'model':'claude-opus-5-6'}})
        cfg=replace(self.cfg,providers={'claude':replace(self.cfg.providers['claude'],model='claude-opus-5-6')})
        out=io.StringIO()
        with patch('kikiops.cli.load',return_value=cfg),redirect_stdout(out):self.assertEqual(main(['provider-plan']),0)
        report=json.loads(out.getvalue());row=next(r for r in report['assignments'] if r['role']=='correctness')
        self.assertEqual(row['model'],'claude-opus-5-6');self.assertEqual(report['model_calls'],0)

    def test_exact_model_transport_accepts_only_matching_usage_metadata(self):
        cfg=replace(self.cfg,providers={'claude':replace(self.cfg.providers['claude'],model='claude-opus-5-6')})
        for mode in ('pinned','wrong-model','missing-model'):
            self.mode(mode);self.enqueue('correctness',mode);task=self.q.claim()
            if mode=='pinned':
                result=run_analysis(task,cfg);self.assertEqual(result['summary'],'Claude fixture only')
                self.assertNotIn('modelUsage',result)
            else:
                with self.assertRaises(Pause):run_analysis(task,cfg)
            self.assertEqual((self.bin/'selected-model').read_text(),'claude-opus-5-6')
        self.assertFalse((self.bin/'codex-called').exists())

    def test_wrong_model_pauses_without_refunding_or_dispatching_reviewer(self):
        cfg=replace(self.cfg,providers={'claude':replace(self.cfg.providers['claude'],model='claude-opus-5-6')})
        self.mode('wrong-model');self.enqueue('correctness','pinned');self.enqueue('reviewer','independent')
        self.assertEqual(drain(self.q,cfg,lambda task:run_analysis(task,cfg),live=True),(1,'paused'))
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.snapshot()['counts'],{'interrupted':1,'ready':1})
        self.assertFalse((self.bin/'codex-called').exists())

    def test_claude_proposes_only_via_existing_patch_and_codex_review(self):
        project=replace(self.project,role_providers={"maintenance":"claude"})
        cfg=replace(self.cfg,projects={"fixture":project},live_proposals=True)
        task,_=self.q.enqueue("fixture","maintenance","proposal","P1","Synthetic task",
                              {"kind":"proposal","head":self.head,"paths":["sample.py"]})
        original=(self.repo/"sample.py").read_text()
        self.assertEqual(drain(self.q,cfg,lambda t:run_analysis(t,cfg),live=True),(2,"queue exhausted"))
        self.assertEqual((self.repo/"sample.py").read_text(),original)
        self.assertTrue((self.bin/"claude-called").exists())
        self.assertTrue((self.bin/"codex-called").exists())
        self.assertEqual(self.q.usage_count(),2)
        self.assertEqual(self.q.snapshot()["counts"],{"waiting_owner":1,"complete":1})

    def test_codex_reports_its_plan_without_a_model_run(self):
        reset=int(time.time())+3600
        def answer(value):
            (self.bin/"codex-usage").write_text(value if isinstance(value,str) else json.dumps(value));return codex_usage()
        primary={"usedPercent":12,"windowDurationMins":300,"resetsAt":reset};secondary={"usedPercent":40,"windowDurationMins":10080,"resetsAt":reset+9}
        limits={"primary":primary,"secondary":secondary,"rateLimitReachedType":None,"planType":"synthetic-private-plan"}
        expected=[{"used":12,"minutes":300,"resets":reset},{"used":40,"minutes":10080,"resets":reset+9}]
        self.assertEqual(answer({"result":{"rateLimits":limits}}),expected)
        self.assertFalse((self.bin/"codex-called").exists())
        self.assertEqual(answer({"result":{"rateLimits":{**limits,"secondary":None}}}),expected[:1])
        self.assertEqual([w["used"] for w in answer({"result":{"rateLimits":{**limits,"rateLimitReachedType":"rate_limit_reached"}}})],[12,100])
        for unknown in ({"error":{"code":-1}},{"result":{}},{"result":{"rateLimits":{**limits,"primary":{"usedPercent":"12"},"secondary":None}}},"ends"):
            self.assertEqual(answer(unknown),[],unknown)

    def test_a_codex_that_never_stops_talking_does_not_hold_the_session(self):
        from kikiops import providers
        notes=iter([b'{"method":"note"}\n']*50);started=time.monotonic();clock=iter(range(1000))
        talking=Mock();talking.return_value.__enter__=lambda s:s;talking.return_value.__exit__=Mock(return_value=False);talking.return_value.select.return_value=[1]
        # A second passes per message, and there is always another one to read.
        with patch.object(providers.selectors,"DefaultSelector",talking),patch.object(providers.os,"read",lambda *a:next(notes)), \
                patch.object(providers.time,"monotonic",lambda:started+next(clock)):
            with self.assertRaisesRegex(ValueError,"No usage answer"):providers._reply(Mock(),2,started+15,bytearray())
        self.assertGreater(len(list(notes)),30)

    def test_a_claude_run_reports_its_plan_and_nothing_about_the_account(self):
        reset=int(time.time())+3600
        def noted(info,mode="success"):
            self.mode(mode);(self.bin/"claude-usage").write_text(json.dumps(info));notes=[]
            task={"id":1,"project":"fixture","role":"correctness","title":"Synthetic task","payload":json.dumps({"kind":"manual","head":self.head})}
            try:run_analysis(task,self.cfg,note=notes.append)
            except Pause:self.assertEqual(mode,"quota")
            return notes[0]
        allowed={"status":"allowed","utilization":0.25,"resetsAt":reset}
        self.assertEqual(noted([allowed]),[{"used":25,"minutes":None,"resets":reset}])
        self.assertEqual(noted([{**allowed,"rateLimitType":"five_hour"},{**allowed,"rateLimitType":"seven_day","utilization":0.5}]),
                         [{"used":25,"minutes":300,"resets":reset},{"used":50,"minutes":10080,"resets":reset}])
        # A percentage instead of the documented fraction is understood too.
        self.assertEqual(noted([{**allowed,"utilization":42}])[0]["used"],42)
        # A refusal ends the run, and is still remembered. So is a plan that already uses paid credits.
        self.assertEqual(noted([{"status":"rejected","resetsAt":reset}],"quota")[0]["used"],100)
        self.assertEqual(noted([{**allowed,"isUsingOverage":True}])[0]["used"],100)
        for unknown in ([],[{"status":"allowed","resetsAt":reset}],[{"status":"allowed","utilization":0.5}],[{**allowed,"utilization":101}],[{**allowed,"utilization":-1}]):
            self.assertEqual(noted(unknown),[],unknown)

    def test_oversized_transport_is_bounded_and_process_terminated(self):
        with subprocess.Popen([sys.executable,"-c","import sys; sys.stdout.buffer.write(b'x'*200000)"],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True) as proc:
            try:
                with self.assertRaises(Pause):bounded_exchange(proc,b"",5,stdout_limit=1024)
            finally:terminate(proc)
            self.assertIsNotNone(proc.returncode)

    def child_command(self, *, leader_exits):
        heartbeat=self.root/"child-heartbeat"
        ready=self.root/"child-ready"
        child='''
import pathlib,signal,sys,time
signal.signal(signal.SIGTERM,signal.SIG_IGN)
heartbeat,ready=map(pathlib.Path,sys.argv[1:])
ready.touch()
deadline=time.monotonic()+15
while time.monotonic()<deadline:
    with heartbeat.open("ab") as stream:stream.write(b".")
    time.sleep(.02)
'''
        leader='''
import pathlib,subprocess,sys,time
subprocess.Popen([sys.executable,"-c",sys.argv[1],sys.argv[2],sys.argv[3]],
                 stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
deadline=time.monotonic()+5
while not pathlib.Path(sys.argv[3]).exists():
    if time.monotonic()>deadline:sys.exit(2)
    time.sleep(.01)
if sys.argv[4]=="wait":time.sleep(15)
'''
        return [sys.executable,"-c",leader,child,str(heartbeat),str(ready),
                "exit" if leader_exits else "wait"],heartbeat

    def child_fixture(self, *, leader_exits):
        command,heartbeat=self.child_command(leader_exits=leader_exits)
        proc=subprocess.Popen(command,
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              start_new_session=True)
        def cleanup():
            try:os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            proc.wait(timeout=5)
            for stream in (proc.stdin,proc.stdout,proc.stderr):
                if stream is not None:stream.close()
        self.addCleanup(cleanup)
        deadline=time.monotonic()+5
        while not heartbeat.exists():
            if time.monotonic()>deadline:self.fail("Synthetic child did not start")
            time.sleep(.01)
        return proc,heartbeat

    def assert_child_stopped(self,heartbeat):
        # A live heartbeat proves that the descendant retained execution after
        # cleanup; no PID-state assumption or mocked signal can satisfy this.
        first=heartbeat.read_bytes()
        time.sleep(.15)
        self.assertEqual(heartbeat.read_bytes(),first,"Provider child still running")

    def test_termination_stops_child_even_when_leader_exits_on_term(self):
        proc,heartbeat=self.child_fixture(leader_exits=False)
        terminate(proc)
        self.assertIsNotNone(proc.returncode)
        self.assert_child_stopped(heartbeat)

    def test_successful_leader_with_detached_stdio_child_is_rejected(self):
        proc,heartbeat=self.child_fixture(leader_exits=True)
        with self.assertRaises(Pause):bounded_exchange(proc,b"",5)
        self.assert_child_stopped(heartbeat)

    def test_child_failure_pauses_and_preserves_dispatch_after_restart(self):
        self.enqueue("reviewer","orphan");self.enqueue("correctness","independent")
        proc,heartbeat=self.child_fixture(leader_exits=True)
        self.assertEqual(drain(self.q,self.cfg,lambda task:bounded_exchange(proc,b"",5),live=True),(1,"paused"))
        self.assert_child_stopped(heartbeat)
        self.q.close();self.q=Queue(self.cfg.state)
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1,"ready":1})
        self.assertEqual(drain(self.q,self.cfg,lambda task:self.fail("unexpected dispatch"),live=True),(0,"paused"))

    def test_only_an_agent_that_may_still_run_needs_a_check_before_work_goes_on(self):
        for error,recovery in ((AgentMayRun("Provider process-group cleanup failed; inspect before recovery"),"1"),(Pause("Usage limit"),"0")):
            with self.subTest(error=error):
                self.enqueue("reviewer",str(error))
                def runner(task):raise error
                self.assertEqual(drain(self.q,self.cfg,runner,live=True),(1,"paused"))
                self.assertEqual(self.q.control("recovery_pending"),recovery)
                if recovery=="1":
                    with self.assertRaises(ValueError):self.q.resume()
                self.q.resume(acknowledge_recovery=True)

    def test_second_interrupt_during_cleanup_keeps_restart_paused(self):
        self.enqueue("reviewer","interrupted-cleanup");self.enqueue("correctness","independent")
        command,heartbeat=self.child_command(leader_exits=False)
        controller='''
import subprocess,sys
from pathlib import Path
from kikiops.config import Config,Project,ROLES
from kikiops.controller import drain
from kikiops.providers import bounded_exchange
from kikiops.store import Queue
root=Path(sys.argv[1]);q=Queue(root/"state")
cfg=Config(q.state,{"fixture":Project("fixture",root/"repo",None,"main",ROLES)},5,20,5,True)
def runner(task):
    worker=subprocess.Popen(sys.argv[2:],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,start_new_session=True)
    (root/"worker-pid").write_text(str(worker.pid))
    return bounded_exchange(worker,b"",10)
drain(q,cfg,runner,live=True)
q.close()
'''
        proc=subprocess.Popen([sys.executable,"-c",controller,str(self.root),*command],
                              stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              start_new_session=True)
        def cleanup():
            if proc.poll() is None:proc.kill()
            proc.wait(timeout=5)
            pidfile=self.root/"worker-pid"
            if pidfile.exists():
                try:os.killpg(int(pidfile.read_text()),signal.SIGKILL)
                except ProcessLookupError:pass
            proc.stdout.close();proc.stderr.close()
        self.addCleanup(cleanup)
        deadline=time.monotonic()+5
        while not heartbeat.exists():
            if time.monotonic()>deadline:self.fail("Synthetic controller did not start worker")
            time.sleep(.01)
        proc.send_signal(signal.SIGINT)
        time.sleep(.2)  # Interrupt the three-second TERM grace, not the exchange.
        proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=5)
        self.q.close();self.q=Queue(self.cfg.state)
        self.assertEqual(drain(self.q,self.cfg,lambda task:self.fail("unsafe restart dispatch"),live=True),(0,"paused"))
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1,"ready":1})
