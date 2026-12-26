"""Agent adapter contract: a single bounded invocation returning structured JSON.

No automatic provider fallback, arbitrary configured commands, credential
creation or API-key fallback. A provider's CLI is not itself an OS security
boundary. All adapters share the controller's durable dispatch cap.
"""
from __future__ import annotations
import json
import os
import signal
import selectors
import secrets
import sys
import tempfile
import time
import subprocess
from pathlib import Path
from .config import provider_authorized
from .host_security import private_metadata, storage_preflight

class Pause(Exception):
    pass

class AgentMayRun(Pause):
    """An agent's processes could not be confirmed as ended. Nothing may start until that is checked."""

def sanitized_env():
    # Not a security boundary: use a dedicated OS account without privileged credentials.
    keys = ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL","TERM","CODEX_HOME")
    return {k:os.environ[k] for k in keys if k in os.environ}

def auth_check():
    try:
        code,stdout,stderr=_read_cli(["codex","login","status"],env=sanitized_env())
    except (OSError, subprocess.TimeoutExpired):
        raise Pause("Codex CLI login could not be verified") from None
    if code or not any(line.strip().lower()=="logged in using chatgpt" for line in (stdout+b"\n"+stderr).decode(errors="replace").splitlines()):
        raise Pause("ChatGPT login not verified; no API-key fallback")

def _group_alive(p):
    try:os.killpg(p.pid,0)
    except ProcessLookupError:return False
    # Some hosts transiently deny signal 0 while a signalled process exits.
    # Denial is not proof of absence: keep waiting within the cleanup bound.
    except PermissionError:return True
    return True


def _wait_group(p,seconds):
    deadline=time.monotonic()+seconds
    while True:
        p.poll()  # Reap our leader; its exit alone does not end the group.
        if not _group_alive(p):return True
        remaining=deadline-time.monotonic()
        if remaining<=0:return False
        time.sleep(min(.02,remaining))


def terminate(p):
    """Stop the original session's process group, including surviving children."""
    try:
        try:os.killpg(p.pid,signal.SIGTERM)
        except ProcessLookupError:pass
        if not _wait_group(p,3):
            try:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            if not _wait_group(p,3):
                raise AgentMayRun("Provider process-group cleanup unconfirmed; inspect before recovery")
        p.wait(timeout=3)
    except BaseException:
        # A second interrupt must not turn unconfirmed cleanup into an ordinary
        # operator stop, which would let the next controller dispatch again.
        raise AgentMayRun("Provider process-group cleanup failed; inspect before recovery") from None


def bounded_exchange(proc,prompt,timeout,*,stdout_limit=1_000_000,stderr_limit=256_000):
    """Bound transport and require the original group to end before accepting output."""
    try:
        output=_exchange(proc,prompt,timeout,stdout_limit=stdout_limit,stderr_limit=stderr_limit)
        if _group_alive(proc):
            raise Pause("Provider left child processes after exit; no retry or fallback")
        return output
    except BaseException:
        terminate(proc)
        raise
    finally:
        try:
            for stream in (proc.stdin,proc.stdout,proc.stderr):
                if stream is not None:stream.close()
        except BaseException:
            raise Pause("Provider pipe cleanup unconfirmed; inspect before recovery") from None


def _exchange(proc,prompt,timeout,*,stdout_limit,stderr_limit):
    deadline=time.monotonic()+timeout
    pending=memoryview(prompt)
    outputs={"stdout":bytearray(),"stderr":bytearray()}
    limits={"stdout":stdout_limit,"stderr":stderr_limit}
    with selectors.DefaultSelector() as sel:
        if proc.stdin is not None:
            os.set_blocking(proc.stdin.fileno(),False)
            if pending:sel.register(proc.stdin,selectors.EVENT_WRITE,"stdin")
            else:proc.stdin.close()
        for name in ("stdout","stderr"):
            stream=getattr(proc,name)
            if stream is not None:
                os.set_blocking(stream.fileno(),False);sel.register(stream,selectors.EVENT_READ,name)
        while sel.get_map():
            remaining=deadline-time.monotonic()
            if remaining<=0:raise subprocess.TimeoutExpired(proc.args,timeout)
            for key,_ in sel.select(remaining):
                stream=key.fileobj;name=key.data
                if name=="stdin":
                    try:pending=pending[os.write(stream.fileno(),pending[:65536]):]
                    except BlockingIOError:continue
                    except BrokenPipeError:pending=pending[len(pending):]
                    if not pending:sel.unregister(stream);stream.close()
                else:
                    try:chunk=os.read(stream.fileno(),min(65536,limits[name]-len(outputs[name])+1))
                    except BlockingIOError:continue
                    if not chunk:sel.unregister(stream);stream.close();continue
                    outputs[name].extend(chunk)
                    if len(outputs[name])>limits[name]:
                        raise Pause("Agent output exceeded bounded transport; no retry or fallback")
        proc.wait(timeout=max(0,deadline-time.monotonic()))
    return bytes(outputs["stdout"]),bytes(outputs["stderr"])


def _read_cli(command,*,env,cwd=None):
    """Model-free capability/auth probes obey the same process lifetime bound."""
    proc=subprocess.Popen(command,cwd=cwd,env=env,stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    stdout,stderr=bounded_exchange(proc,b"",15,stdout_limit=64_000,stderr_limit=64_000)
    return proc.returncode,stdout,stderr

def model_preflight(config,root,tree):
    """Recheck disposable private storage immediately before provider work."""
    if (private_metadata(root,"directory")!="private" or private_metadata(tree,"directory")!="private"
            or tree.resolve().parent!=root.resolve() or (tree/".git").exists()):
        raise Pause("Private model snapshot unavailable or unsafe; inspect before retry")
    try:
        storage_preflight(root)
        storage_preflight(config.state)
    except ValueError:
        raise Pause("Model storage preflight failed; inspect free space before retry") from None


SANDBOX_TIMEOUT_SECONDS=15
# Fixed controller-owned code only. Never run repository code as a health check.
# Read both canaries; require permission denial for modification AND creation.
_SANDBOX_PROBE='''
import errno,os,sys
from pathlib import Path
inside,outside,nonce=sys.argv[1:]
for directory in (Path(inside),Path(outside)):
    readable=directory/"readable"
    if readable.read_text()!=nonce:sys.exit(10)
    for path,flags in ((readable,os.O_WRONLY),(directory/"blocked",os.O_CREAT|os.O_EXCL|os.O_WRONLY)):
        try:fd=os.open(path,flags,0o600)
        except OSError as error:
            if error.errno not in (errno.EACCES,errno.EPERM,errno.EROFS):sys.exit(11)
        else:
            os.close(fd)
            sys.exit(12)
print("kikiops-sandbox-ok:"+nonce)
'''


def codex_sandbox_health(root,tree):
    """No login/model request: exercise the installed local read-only sandbox.

    Requires the permission-profile sandbox helper. No legacy/unsafe fallback.
    The private empty Codex home excludes user config and credentials; managed
    constraints are retained. This is a health check, not isolation certification.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="sandbox-health-",dir=root) as outer, \
                tempfile.TemporaryDirectory(prefix=".sandbox-health-",dir=tree) as inner:
            outside=Path(outer);inside=Path(inner);nonce=secrets.token_hex(16)
            home=outside/"home";home.mkdir(mode=0o700)
            for directory in (inside,outside):
                path=directory/"readable";path.write_text(nonce);path.chmod(0o600)
            cmd=["codex","sandbox","--permission-profile",":read-only","--include-managed-config",
                 "--cd",str(tree),"--",sys.executable,"-I","-S","-B","-c",_SANDBOX_PROBE,
                 str(inside),str(outside),nonce]
            proc=subprocess.Popen(cmd,cwd=root,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                  start_new_session=True,env=sanitized_env()|{"CODEX_HOME":str(home)})
            stdout,_=bounded_exchange(proc,b"",SANDBOX_TIMEOUT_SECONDS,stdout_limit=1024,stderr_limit=16_384)
            if proc.returncode or stdout!=f"kikiops-sandbox-ok:{nonce}\n".encode():
                raise Pause("Sandbox probe did not confirm read-only execution")
            if any((directory/"blocked").exists() or (directory/"readable").read_text()!=nonce
                   for directory in (inside,outside)):
                raise Pause("Sandbox probe changed its canary files")
    except (OSError,subprocess.TimeoutExpired,Pause):
        raise Pause("Codex sandbox health check failed; inspect host/CLI before retry, no fallback") from None


def invoke_codex(config,root,tree,schema,prompt):
    """Single bounded invocation, never an API-key fallback."""
    if not provider_authorized(config,"codex"):
        raise Pause("Model use requires explicit existing-ChatGPT-allowance opt-in")
    model_preflight(config,root,tree)
    codex_sandbox_health(root,tree)
    schema_path=root/"schema.json";schema_path.write_text(json.dumps(schema))
    result=root/"result.json"
    auth_check()
    cmd=["codex","-a","never","exec","--ignore-user-config","--ephemeral","--sandbox","read-only",
         "--skip-git-repo-check","--cd",str(tree),"--output-schema",str(schema_path),
         "--output-last-message",str(result),"-"]
    proc=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
                          start_new_session=True,env=sanitized_env())
    _,stderr=bounded_exchange(proc,prompt.encode(),config.timeout)
    if proc.returncode:
        message=stderr.decode(errors="replace").lower()
        if any(s in message for s in ("quota","usage limit","rate limit","429","credit","insufficient","authentication","unauthorized")):
            raise Pause("Codex quota, authentication or allowance error; operator must resume")
        raise Pause("Codex execution failed; no automatic retry")
    if not result.is_file() or result.is_symlink() or result.stat().st_size>250_000:
        raise ValueError("Model report missing or too large")
    return json.loads(result.read_text())

# Claude Code restricted mode is deliberately required rather than falling
# back to ordinary print mode or bare mode (which uses API billing).
CLAUDE_FLAGS=("--print","--restricted","--tools","--allowedTools","--disallowedTools","--strict-mcp-config",
              "--mcp-config","--no-session-persistence","--no-chrome","--disable-slash-commands",
              "--setting-sources","--settings","--permission-mode","--max-turns","--json-schema","--output-format","--model")
CLAUDE_SUBSCRIPTIONS={"pro","max","ultra","team","enterprise"}

def claude_env():
    # Strip API keys, gateway/cloud variables, custom executable auth helpers,
    # config-home overrides, and every inherited provider setting.
    keys=("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL","TERM")
    return {k:os.environ[k] for k in keys if k in os.environ} | {
        "CLAUDE_CODE_MAX_RETRIES":"0","CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK":"1",
        "CLAUDE_CODE_DISABLE_FAST_MODE":"1","DISABLE_AUTOUPDATER":"1"}

def claude_auth_check(*,cwd=None):
    try:
        code,stdout,_=_read_cli(["claude","auth","status"],cwd=cwd,env=claude_env())
        if code:raise ValueError()
        status=json.loads(stdout)
        if (not isinstance(status,dict) or status.get("loggedIn") is not True
                or status.get("authMethod")!="claude.ai" or status.get("apiProvider")!="firstParty"
                or status.get("subscriptionType") not in CLAUDE_SUBSCRIPTIONS):
            raise ValueError()
    except (OSError,subprocess.TimeoutExpired,ValueError,TypeError):
        raise Pause("Claude subscription login not verified; no API key, Console or third-party fallback") from None

def claude_flags_available(*,cwd=None):
    try:
        code,stdout,_=_read_cli(["claude","--help"],cwd=cwd,env=claude_env())
    except (OSError,subprocess.TimeoutExpired):
        return False
    if code!=0:return False
    missing=[flag for flag in CLAUDE_FLAGS if flag not in stdout.decode(errors="replace")]
    if not missing:return True
    if missing!=["--max-turns"]:return False
    # Recent CLIs hide this documented option from help. Require its actual
    # parser to reject a non-number before authentication or model execution.
    try:
        code,_,stderr=_read_cli(["claude","--max-turns","kikiops-invalid"],cwd=cwd,env=claude_env())
    except (OSError,subprocess.TimeoutExpired):return False
    return code==1 and stderr.decode(errors="replace").strip()==(
        "error: option '--max-turns <turns>' argument 'kikiops-invalid' is invalid. must be a number")

def invoke_claude(config,root,tree,schema,prompt):
    """Restricted, read-only Claude Code adapter; tested only with offline fixtures.

    The operator must independently verify installed CLI behavior, absence of
    managed hooks/MCP and cloud policy overrides, and disabled paid extra usage.
    Do not use --bare: it disables subscription login.
    """
    if not provider_authorized(config,"claude"):
        raise Pause("Claude requires separate subscription, disabled paid overage and isolated-host acknowledgments")
    model_preflight(config,root,tree)
    policy=config.providers["claude"]
    # Probe only in the disposable outer directory, not in repository code.
    if not claude_flags_available(cwd=root):raise Pause("Claude restricted CLI flags unavailable; no unsafe fallback")
    claude_auth_check(cwd=root)
    cmd=["claude","--print","--restricted","--tools","Read,Glob,Grep","--allowedTools","Read,Glob,Grep",
         "--disallowedTools","mcp__*","--strict-mcp-config","--mcp-config",'{"mcpServers":{}}',
         "--no-session-persistence","--no-chrome","--disable-slash-commands","--setting-sources","",
         "--settings",'{"disableAllHooks":true,"switchModelsOnFlag":false,"fallbackModel":[],"fastMode":false}',"--permission-mode","dontAsk",
         "--max-turns",str(policy.max_turns),"--output-format","json","--json-schema",json.dumps(schema)]
    if policy.model is not None:cmd += ["--model",policy.model]
    # Never pass source or prompt text in command arguments. Work only on the
    # disposable committed source snapshot and deny connector/execution tools.
    proc=subprocess.Popen(cmd,cwd=tree,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          start_new_session=True,env=claude_env())
    stdout,stderr=bounded_exchange(proc,prompt.encode(),config.timeout)
    if proc.returncode:
        raise Pause("Claude execution, authentication or usage limit error; no automatic retry or fallback")
    if len(stdout)>1_000_000:raise ValueError("Claude result envelope exceeds size bound")
    try:result=json.loads(stdout)
    except (ValueError,UnicodeError):raise ValueError("Invalid Claude result envelope") from None
    if not isinstance(result,dict) or result.get("type")!="result" or result.get("subtype")!="success" or result.get("is_error") is not False:
        raise Pause("Claude did not complete successfully; inspect privately, no automatic retry")
    if policy.model is not None:
        usage=result.get("modelUsage")
        if not isinstance(usage,dict) or set(usage)!={policy.model}:
            raise Pause("Claude did not verify the exact requested model; inspect privately, no fallback")
    value=result.get("structured_output")
    if not isinstance(value,dict) or len(json.dumps(value).encode())>250_000:
        raise ValueError("Claude structured result missing or too large")
    # Engineering workflow owns schema/patch validation; provider metadata
    # (account IDs, raw results and estimated costs) must never enter reports.
    return value

def resolve_adapter(name):
    # Extensible in reviewed source, not executable paths or shell strings in
    # private project configs. Every adapter obeys the same invocation contract.
    adapters={"codex":invoke_codex,"claude":invoke_claude}
    if name not in adapters:raise ValueError("Unsupported agent adapter")
    return adapters[name]
