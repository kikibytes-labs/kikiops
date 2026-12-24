"""Offline provider routing and real subprocess fixture tests. No models contacted."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from kikiops.config import (Config, Project, ProviderPolicy, ROLES, load,
                            provider_for, provider_authorized, live_providers_authorized)
from kikiops.controller import drain
from kikiops.providers import Pause, CLAUDE_FLAGS, invoke_claude, resolve_adapter, bounded_exchange, terminate
from kikiops.runner import git, run_analysis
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
    print(" ".join(FLAGS if mode!="missing-flags" else ["--print"]))
    sys.exit(0)
if args==["auth","status"]:
    auth={"loggedIn":True,"authMethod":"claude.ai","apiProvider":"firstParty","subscriptionType":"pro"}
    if mode=="api-key":auth["authMethod"]="api_key"
    if mode=="console":auth["subscriptionType"]=None
    if mode=="third-party":auth["apiProvider"]="bedrock"
    if mode=="unknown-plan":auth["subscriptionType"]="unknown"
    print(json.dumps(auth));sys.exit(0)
path.joinpath("claude-called").touch()
assert "--restricted" in args and "--bare" not in args
assert "--dangerously-skip-permissions" not in args
assert args[args.index("--tools")+1]=="Read,Glob,Grep"
assert args[args.index("--allowedTools")+1]=="Read,Glob,Grep"
assert args[args.index("--disallowedTools")+1]=="mcp__*"
assert json.loads(args[args.index("--mcp-config")+1])=={"mcpServers":{}}
assert args[args.index("--permission-mode")+1]=="dontAsk"
assert args[args.index("--settings")+1]=='{"disableAllHooks":true}'
assert args[args.index("--max-turns")+1]=="4"
assert "--no-session-persistence" in args and "--no-chrome" in args and "--strict-mcp-config" in args
assert pathlib.Path.cwd().name=="source"
assert pathlib.Path("sample.py").is_file()
assert not pathlib.Path(".git").exists()
prompt=sys.stdin.read()
assert "Synthetic task" in prompt
assert not any("Synthetic task" in x for x in args)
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
if mode=="error-envelope":envelope["is_error"]=True
if mode=="missing-output":envelope.pop("structured_output")
print(json.dumps(envelope))
'''
CODEX_FIXTURE='''
import json,pathlib,sys
if sys.argv[1:3]==["login","status"]:
    print("Logged in using ChatGPT");sys.exit(0)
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

    def test_quota_stops_without_retry_or_fallback(self):
        self.mode("quota")
        self.enqueue("correctness","quota");self.enqueue("reviewer","other")
        self.assertEqual(drain(self.q,self.cfg,lambda task:run_analysis(task,self.cfg),live=True),(1,"paused"))
        self.assertTrue((self.bin/"claude-called").exists())
        self.assertFalse((self.bin/"codex-called").exists())
        self.assertEqual(self.q.usage_count(),1)
        self.assertEqual(self.q.snapshot()["counts"],{"interrupted":1,"ready":1})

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
        raw["providers"]["claude"]["command"]="shell"
        cfg.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):load(cfg)
        with self.assertRaises(ValueError):resolve_adapter("untrusted-shell")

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

    def test_oversized_transport_is_bounded_and_process_terminated(self):
        with subprocess.Popen([sys.executable,"-c","import sys; sys.stdout.buffer.write(b'x'*200000)"],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True) as proc:
            try:
                with self.assertRaises(Pause):bounded_exchange(proc,b"",5,stdout_limit=1024)
            finally:terminate(proc)
            self.assertIsNotNone(proc.returncode)
