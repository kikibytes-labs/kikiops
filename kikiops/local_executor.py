"""Explicitly local, existing-image-only Docker validation transport.

A container is defense in depth; a trusted local engine and isolated host remain
operator prerequisites. No host-command fallback, image pull or build.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading

TAIL_BYTES=32*1024


class LocalDocker:
    def __init__(self, plan, private_root):
        self.plan=plan
        self.root=private_root
        self.socket=Path(plan["docker_socket"]).expanduser().resolve()
        if not self.socket.is_socket():
            raise ValueError("Configured local Unix Docker socket unavailable")
        docker=shutil.which("docker")
        if not docker or os.getuid()==0 or os.getgid()==0:
            raise ValueError("Existing Docker CLI and non-root validation account required")
        self.client=private_root/"docker-client";self.client.mkdir(mode=0o700)
        self.prefix=[str(Path(docker).resolve()),"--config",str(self.client),"--host","unix://"+str(self.socket)]
        self.env={k:os.environ[k] for k in ("PATH","LANG","LC_ALL","TMPDIR") if k in os.environ}
        self.env["HOME"]=str(self.client)
        self.env["DOCKER_CLI_HINTS"]="false"

    def read(self,args):
        p=subprocess.run([*self.prefix,*args],env=self.env,stdin=subprocess.DEVNULL,
                         capture_output=True,timeout=20,check=False)
        if p.returncode:
            raise ValueError("Local Docker engine/image unavailable; no pull or fallback")
        return p.stdout.decode("utf-8").strip()

    def fingerprint(self):
        raw=self.read(["image","inspect","--format","{{.Id}}|{{.Os}}|{{.Architecture}}|{{json .Config.Volumes}}",self.plan["image_id"]])
        fields=raw.split("|",3)
        if len(fields)!=4 or fields[0]!=self.plan["image_id"] or fields[1]!="linux":
            raise ValueError("Exact local Linux image ID required")
        # Only request needed metadata, not image environment/config or credentials.
        if json.loads(fields[3]):
            raise ValueError("Use an approved validation image without declared volumes")
        identity=self.read(["info","--format","{{.ID}}|{{.ServerVersion}}|{{.OSType}}|{{.Architecture}}|{{.KernelVersion}}"])
        if len(identity.split("|"))!=5 or not identity.split("|")[0]:
            raise ValueError("Local engine identity unavailable")
        return {"engine":identity,"image":fields[0],"architecture":fields[2],
                "uid":os.getuid(),"gid":os.getgid()}

    def command(self, name, source, check):
        source=str(source.resolve())
        if "," in source or "\n" in source:
            raise ValueError("Unsupported temporary bind path")
        limits=self.plan["resources"]
        return [*self.prefix,"run","--name",name,"--rm","--pull=never","--network=none",
                "--read-only","--cap-drop=ALL","--security-opt=no-new-privileges",
                "--no-healthcheck","--init","--log-driver=none","--ipc=private",
                "--pids-limit",str(limits["pids"]),"--cpus",str(limits["cpus"]),
                "--memory",str(limits["memory_mb"])+"m","--memory-swap",str(limits["memory_mb"])+"m",
                "--user",f"{os.getuid()}:{os.getgid()}",
                "--tmpfs","/tmp:rw,nosuid,nodev,size=256m","--env","HOME=/tmp",
                "--env","TMPDIR=/tmp","--env","CI=true",
                "--mount",f"type=bind,source={source},target=/input,readonly",
                "--tmpfs",f"/workspace:rw,nosuid,nodev,size={limits['workspace_mb']}m,uid={os.getuid()},gid={os.getgid()},mode=0700",
                "--workdir","/workspace","--entrypoint","/bin/sh",
                self.plan["image_id"],"-c",'/bin/cp -R -p /input/. /workspace/ && exec "$@"',
                "kikiops-check",*check["argv"]]

    def cleanup(self,name):
        try:
            p=subprocess.run([*self.prefix,"container","rm","--force","--volumes",name],
                             env=self.env,stdin=subprocess.DEVNULL,capture_output=True,timeout=20,check=False)
            return p.returncode==0 or b"No such container" in p.stderr
        except (OSError,subprocess.TimeoutExpired):
            return False

    def run(self, source, check, *, name):
        tail=bytearray()
        try:
            p=subprocess.Popen(self.command(name,source,check),env=self.env,stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
        except OSError:
            return {"status":"blocked","exit_code":None,"output_tail":"","detail":"Local executor could not start","cleanup_confirmed":True}
        def drain():
            with p.stdout:
                while True:
                    chunk=p.stdout.read(8192)
                    if not chunk:break
                    tail.extend(chunk)
                    if len(tail)>TAIL_BYTES:del tail[:-TAIL_BYTES]
        thread=threading.Thread(target=drain,daemon=True);thread.start()
        try:
            code=p.wait(timeout=check["timeout_seconds"])
        except BaseException as exc:
            try:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            p.wait()
            cleaned=self.cleanup(name)
            thread.join(timeout=2)
            if isinstance(exc,subprocess.TimeoutExpired):
                return {"status":"timeout" if cleaned else "blocked","exit_code":None,
                        "output_tail":tail.decode(errors="replace"),
                        "detail":"Timeout; stopped container" if cleaned else "Container cleanup unconfirmed; stop validation",
                        "cleanup_confirmed":cleaned}
            raise
        thread.join(timeout=2)
        if thread.is_alive():
            cleaned=self.cleanup(name)
            return {"status":"blocked","exit_code":code,"output_tail":"","detail":"Output or process completion unconfirmed",
                    "cleanup_confirmed":cleaned}
        if not self.cleanup(name):
            return {"status":"blocked","exit_code":code,"output_tail":tail.decode(errors="replace"),
                    "detail":"Container cleanup unconfirmed; stop validation","cleanup_confirmed":False}
        status="passed" if code==0 else ("blocked" if code in (125,126,127) else "failed")
        return {"status":status,"exit_code":code,"output_tail":tail.decode(errors="replace"),
                "detail":"Container exit observed","cleanup_confirmed":True}
