"""Explicitly local, existing-image-only Docker validation transport.

A container is defense in depth; a trusted local engine and isolated host remain
operator prerequisites. No host-command fallback, image pull or build.
"""
from __future__ import annotations
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import tarfile
import tempfile
import subprocess
import threading
import time

from .config import MAX_SNAPSHOT_FILES
from .host_security import private_metadata, storage_preflight
from .validation_snapshot import (safe_path, validate_commit_evidence, validate_history_limits, pack_header,
                                  HISTORY_SUMMARY)
from .github import SHA

TAIL_BYTES=32*1024
HISTORY_NAME=".kikiops-history.pack"
SHA256=re.compile(r"^[0-9a-f]{64}$")


class Stopped(Exception):
    """Another check of the same run was interrupted, so this one ends too."""


def _finish(process, timeout, stop):
    """Wait for the exit code. Checks that run side by side also listen for a stop."""
    if stop is None:return process.wait(timeout=timeout)
    deadline=time.monotonic()+timeout
    while True:
        if stop.is_set():raise Stopped()
        remaining=deadline-time.monotonic()
        try:return process.wait(timeout=max(0,min(remaining,0.2)))
        except subprocess.TimeoutExpired:
            if remaining<=0:raise


class LocalDocker:
    # Each archive may hold a whole history, so only one at a time is measured and written.
    packing=threading.Lock()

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
        raw=self.read(["image","inspect","--format",'{{.Id}}|{{.Os}}|{{.Architecture}}|{{json (index .Config "Volumes")}}',self.plan["image_id"]])
        fields=raw.split("|",3)
        if len(fields)!=4 or fields[0]!=self.plan["image_id"] or fields[1]!="linux":
            raise ValueError("Exact local Linux image ID required")
        # Only request needed metadata, not image environment/config or credentials.
        if json.loads(fields[3]):
            raise ValueError("Use an approved validation image without declared volumes")
        keys=("ID","ServerVersion","OSType","Architecture","KernelVersion","CgroupDriver","CgroupVersion",
              "SecurityOptions","MemoryLimit","SwapLimit","PidsLimit","CPUCfsQuota","CPUCfsPeriod")
        template="{"+",".join('"'+k+'":{{json .'+k+'}}' for k in keys)+"}"
        identity=json.loads(self.read(["info","--format",template]))
        if (not isinstance(identity,dict) or set(identity)!=set(keys)
                or any(not isinstance(identity[k],str) or not identity[k] for k in keys[:7])
                or identity["OSType"]!="linux" or identity["CgroupDriver"]!="systemd" or identity["CgroupVersion"]!="2"
                or any(identity[k] is not True for k in keys[8:])
                or not isinstance(identity["SecurityOptions"],list)
                or any(not isinstance(x,str) for x in identity["SecurityOptions"])
                or not {"name=rootless","name=seccomp,profile=builtin","name=cgroupns"}.issubset(identity["SecurityOptions"])):
            raise ValueError("Rootless engine with seccomp and delegated cgroup v2 resource controls required")
        result={"engine":identity,"image":fields[0],"architecture":fields[2],"transfer":"private-tar-v2",
                "uid":os.getuid(),"gid":os.getgid(),"workspace_exec":self.plan.get("workspace_exec") is True,
                "git_index":self.plan.get("git_index") is True}
        if self.plan.get("git_commit") is True:result["git_commit"]=True
        if "git_history" in self.plan:result["git_history"]=validate_history_limits(self.plan["git_history"])
        return result

    def _history_data(self, index):
        """Validated history metadata, or None when the policy is not enabled."""
        if "git_history" not in self.plan:return None
        limits=validate_history_limits(self.plan["git_history"]);history=index["history"]
        if (self.plan.get("git_commit") is not True or not isinstance(history,dict)
                or set(history)!={"path",*HISTORY_SUMMARY} or not isinstance(history["path"],Path)
                or any(type(history[k]) is not int for k in ("objects","unpacked_bytes","pack_bytes"))
                or not 1<=history["objects"]<=limits["max_objects"]
                or not 1<=history["unpacked_bytes"]<=limits["max_unpacked_mb"]*1024*1024
                or not 32<history["pack_bytes"]<=limits["max_pack_mb"]*1024*1024
                or not isinstance(history["pack_checksum"],str) or not SHA.fullmatch(history["pack_checksum"])
                or any(not isinstance(history[k],str) or not SHA256.fullmatch(history[k])
                       for k in ("pack_sha256","inventory_digest"))):
            raise ValueError("Exact bounded history evidence and approved policy required")
        return history

    def _index_data(self, index):
        enabled=self.plan.get("git_index") is True
        commit=self.plan.get("git_commit",False)
        if type(commit) is not bool or (commit and not enabled):
            raise ValueError("Commit evidence requires approved index policy")
        if not enabled and index is None:return {},b""
        keys={"candidate","tree","entries"}|({"commit"} if commit else set())|({"history"} if "git_history" in self.plan else set())
        if (not enabled or not isinstance(index,dict) or set(index)!=keys
                or any(not isinstance(index[k],str) or not SHA.fullmatch(index[k]) for k in ("candidate","tree"))
                or not isinstance(index["entries"],list) or not 1<=len(index["entries"])<=MAX_SNAPSHOT_FILES):
            raise ValueError("Exact controller index evidence and approved policy required")
        if commit:validate_commit_evidence(index["commit"],index["candidate"],index["tree"])
        history=self._history_data(index)
        reserved={".kikiops-index"}|({".kikiops-commit"} if commit else set())|({HISTORY_NAME} if history else set())
        expected={};data=bytearray()
        for entry in index["entries"]:
            if not isinstance(entry,list) or len(entry)!=3 or any(not isinstance(v,str) for v in entry):
                raise ValueError("Invalid index entry")
            name,mode,oid=entry
            path=safe_path(name.encode()).as_posix()
            if (path in expected or path.split("/")[0].casefold() in reserved
                    or mode not in ("100644","100755") or not SHA.fullmatch(oid)):
                raise ValueError("Invalid or conflicting index entry")
            expected[path]=(mode,oid)
            data.extend((mode+" "+oid+"\t"+path).encode()+b"\0")
            if len(data)>self.plan["max_snapshot_mb"]*1024*1024:
                raise ValueError("Index evidence exceeds snapshot budget")
        return expected,bytes(data)

    def _index_setup(self, index):
        # Fixed commands and checked hexadecimal tree IDs only. Restrictions are
        # local to bootstrap; test-created repositories keep their own Git env.
        self._index_data(index)
        if index is None:return ""
        git=("/usr/bin/env -i HOME=/tmp PATH=/usr/bin:/bin GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
             "GIT_ALLOW_PROTOCOL= GIT_NO_LAZY_FETCH=1 GIT_TERMINAL_PROMPT=0 "
             "GIT_NO_REPLACE_OBJECTS=1 /usr/bin/git -c core.hooksPath=/dev/null "
             "-c core.fsmonitor=false ")
        history=self._history_data(index)
        if history is not None:return self._history_setup(index,history,git)
        commit=""
        if self.plan.get("git_commit") is True:
            commit=('[ "$('+git+'hash-object -w -t commit --stdin < .kikiops-commit)" = "'+index["candidate"]+'" ] && '
                    +git+'update-ref --no-deref HEAD '+index["candidate"]+' && '
                    'printf "%s\n" "'+index["candidate"]+'" > .git/shallow && '
                    '/bin/rm -- .kikiops-commit && ')
        return ('[ ! -e .git ] && [ ! -L .git ] && '+git+'init --quiet --object-format=sha1 --template= && '
                +git+'update-index -z --index-info < .kikiops-index && '
                '[ "$('+git+'write-tree --missing-ok)" = "'+index["tree"]+'" ] && '
                'printf "%s\n" "'+index["candidate"]+'" "'+index["tree"]+'" > .git/kikiops-index-only && '
                +commit+'/bin/rm -- .kikiops-index && ')

    def _history_setup(self, index, history, git):
        # A strict import checks every object ID and link in the exact pack. The
        # traversal then proves the candidate reaches precisely that many objects
        # without shallow, missing or additional objects. No index-only marker is
        # written. Any failure is blocked evidence (125), never a check result.
        pack=".git/objects/pack/pack-"+history["pack_checksum"]+".pack"
        candidate,tree=index["candidate"],index["tree"]
        steps=['[ ! -e .git ]','[ ! -L .git ]',git+'init --quiet --object-format=sha1 --template=',
               '/bin/mv -- '+HISTORY_NAME+' '+pack,
               '[ "$('+git+'index-pack --strict '+pack+')" = "'+history["pack_checksum"]+'" ]',
               '[ "$('+git+'hash-object -t commit --stdin < .kikiops-commit)" = "'+candidate+'" ]',
               git+'update-ref --no-deref HEAD '+candidate,
               '[ "$('+git+'rev-parse --verify HEAD^{tree})" = "'+tree+'" ]',
               '[ "$('+git+'rev-parse --is-shallow-repository)" = false ]',
               '[ "$('+git+'rev-list --objects --no-object-names HEAD -- | /usr/bin/wc -l)" -eq '+str(history["objects"])+' ]',
               git+'update-index -z --index-info < .kikiops-index',
               '[ "$('+git+'write-tree)" = "'+tree+'" ]',
               '/bin/rm -- .kikiops-index .kikiops-commit']
        return '{ '+' && '.join(steps)+'; } || exit 125; '

    def _archive(self, source, stream, *, index=None):
        # Source is already an exact materialized Git tree. Recheck the transport
        # boundary without following links or exporting host ownership/metadata.
        if private_metadata(source,"directory")!="private":
            raise ValueError("Private snapshot required")
        def identity(info):
            return tuple(getattr(info,k) for k in ("st_dev","st_ino","st_mode","st_uid","st_gid","st_nlink","st_size","st_mtime_ns","st_ctime_ns"))
        expected,index_data=self._index_data(index)
        metadata=[]
        if index is not None:
            payloads=[(".kikiops-index",index_data)]
            if self.plan.get("git_commit") is True:payloads.append((".kikiops-commit",index["commit"]))
            for name,data in payloads:
                member=tarfile.TarInfo(name);member.mode=0o600;member.size=len(data)
                metadata.append((member,data))
        reserved={member.name.casefold() for member,_ in metadata}
        # The pack has its own approved byte limit, separate from the snapshot's.
        history=None if index is None else self._history_data(index);pack=None
        if history is not None:
            pack=tarfile.TarInfo(HISTORY_NAME);pack.mode=0o600;pack.size=history["pack_bytes"]
            pack_info=history["path"].lstat();reserved.add(HISTORY_NAME)
            if (private_metadata(history["path"],"file")!="private" or pack_info.st_nlink!=1
                    or pack_info.st_size!=pack.size):
                raise ValueError("Private exact history pack required")
        entries=[];files=set();total=sum(member.size for member,_ in metadata);archive_bytes=2*tarfile.BLOCKSIZE
        for member,_ in metadata:
            archive_bytes+=len(member.tobuf(format=tarfile.PAX_FORMAT))+(member.size+511)//512*512
        if pack is not None:
            archive_bytes+=len(pack.tobuf(format=tarfile.PAX_FORMAT))+(pack.size+511)//512*512
        for path in source.rglob("*"):
            info=path.lstat();relative=safe_path(path.relative_to(source).as_posix().encode()).as_posix()
            directory=stat.S_ISDIR(info.st_mode)
            if index is not None:
                if relative.split("/")[0].casefold() in reserved:
                    raise ValueError("Reserved index evidence path in source")
                if not directory:
                    files.add(relative)
                    mode="100755" if info.st_mode&0o100 else "100644"
                    if relative not in expected or expected[relative][0]!=mode:
                        raise ValueError("Snapshot paths or modes differ from index evidence")
            if (info.st_uid!=os.getuid() or info.st_mode&0o077
                    or not (directory or stat.S_ISREG(info.st_mode))
                    or (not directory and info.st_nlink!=1)):
                raise ValueError("Unsafe snapshot transport entry")
            member=tarfile.TarInfo(relative)
            member.type=tarfile.DIRTYPE if directory else tarfile.REGTYPE
            member.mode=0o700 if directory or info.st_mode&0o100 else 0o600
            member.size=0 if directory else info.st_size
            total+=member.size
            entries.append((path,info,member))
            if len(entries)+len(metadata)+(pack is not None)>MAX_SNAPSHOT_FILES or total>self.plan["max_snapshot_mb"]*1024*1024:
                raise ValueError("Snapshot transport exceeds bounded size/count")
            archive_bytes+=len(member.tobuf(format=tarfile.PAX_FORMAT))+(member.size+511)//512*512
        if not entries:raise ValueError("Empty snapshot transport")
        if index is not None and files!=set(expected):raise ValueError("Incomplete index snapshot")
        archive_bytes=((archive_bytes+tarfile.RECORDSIZE-1)//tarfile.RECORDSIZE)*tarfile.RECORDSIZE
        storage_preflight(self.root,required_bytes=archive_bytes,allocation_units=1)
        with tarfile.open(fileobj=stream,mode="w",format=tarfile.PAX_FORMAT) as archive:
            for path,info,member in entries:
                if member.isdir():archive.addfile(member);continue
                with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),"rb") as source_file:
                    if identity(os.fstat(source_file.fileno()))!=identity(info):
                        raise ValueError("Snapshot changed before transfer")
                    if index is not None:
                        h=hashlib.sha1(f"blob {member.size}\0".encode(),usedforsecurity=False)
                        while chunk:=source_file.read(1024*1024):h.update(chunk)
                        if h.hexdigest()!=expected[member.name][1]:
                            raise ValueError("Snapshot bytes differ from index evidence")
                        source_file.seek(0)
                    archive.addfile(member,source_file)
                    if identity(os.fstat(source_file.fileno()))!=identity(info):
                        raise ValueError("Snapshot changed during transfer")
            for member,data in metadata:archive.addfile(member,io.BytesIO(data))
            if pack is not None:
                with os.fdopen(os.open(history["path"],os.O_RDONLY|os.O_NOFOLLOW),"rb") as source_file:
                    if (identity(os.fstat(source_file.fileno()))!=identity(pack_info)
                            or source_file.read(12)!=pack_header(history["objects"])):
                        raise ValueError("History pack changed before transfer")
                    source_file.seek(0)
                    if hashlib.file_digest(source_file,"sha256").hexdigest()!=history["pack_sha256"]:
                        raise ValueError("History pack bytes differ from approved evidence")
                    source_file.seek(0);archive.addfile(pack,source_file)
                    if identity(os.fstat(source_file.fileno()))!=identity(pack_info):
                        raise ValueError("History pack changed during transfer")
        if stream.tell()>archive_bytes:raise ValueError("Snapshot archive exceeded capacity budget")
        stream.seek(0)

    def _mount_guard(self):
        # Read effective flags before accepting any source. Linux mountinfo
        # expresses executable mounts by the absence of noexec.
        expected="executable" if self.plan.get("workspace_exec") is True else "noexec"
        return (
            'workspace_mounts=0; tmp_mounts=0; '
            'while IFS=" " read -r mount_id parent device root target options rest; do '
            'case "$target" in /tmp|/workspace) '
            'for required in rw nosuid nodev; do '
            'case ",$options," in *,$required,*) ;; *) exit 125;; esac; done; '
            'case ",$options," in *,noexec,*) execution=noexec;; *) execution=executable;; esac; '
            'case "$target" in /tmp) '
            '[ "$execution" = noexec ] || exit 125; tmp_mounts=$((tmp_mounts+1));; '
            '/workspace) [ "$execution" = '+expected+' ] || exit 125; '
            'workspace_mounts=$((workspace_mounts+1));; esac;; esac; '
            'done < /proc/self/mountinfo; '
            '[ "$tmp_mounts" = 1 ] && [ "$workspace_mounts" = 1 ] || exit 125; ')

    def command(self, name, source, check, *, index=None):
        limits=check.get("resources",self.plan["resources"])
        executable=self.plan.get("workspace_exec") is True
        execution="exec" if executable else "noexec"
        temp="/workspace/.kikiops-test-tmp" if executable else "/tmp"
        scratch='/bin/mkdir -- /workspace/.kikiops-test-tmp && ' if executable else ''
        # Check actual container limits before extracting or executing source.
        # An engine claiming support while ignoring flags must also fail closed.
        expected={"memory.max":str(limits["memory_mb"]*1024*1024),"memory.swap.max":"0",
                  "pids.max":str(limits["pids"]),"cpu.max":str(limits["cpus"]*100000)+" 100000"}
        guard="".join('IFS= read -r value < /sys/fs/cgroup/'+key+' && [ "$value" = "'+value+'" ] || exit 125; '
                      for key,value in expected.items())+self._mount_guard()
        return [*self.prefix,"run","--interactive","--name",name,"--rm","--pull=never","--network=none",
                "--read-only","--cap-drop=ALL","--security-opt=no-new-privileges",
                "--no-healthcheck","--init","--log-driver=none","--ipc=private",
                "--pids-limit",str(limits["pids"]),"--cpu-quota",str(limits["cpus"]*100000),"--cpu-period","100000",
                "--memory",str(limits["memory_mb"])+"m","--memory-swap",str(limits["memory_mb"])+"m",
                "--user",f"{os.getuid()}:{os.getgid()}",
                "--tmpfs","/tmp:rw,nosuid,nodev,noexec,size=256m","--env","HOME=/tmp",
                "--env","TMPDIR="+temp,"--env","CI=true","--env","TAR_OPTIONS=",
                "--tmpfs",f"/workspace:rw,nosuid,nodev,{execution},size={limits['workspace_mb']}m,uid={os.getuid()},gid={os.getgid()},mode=0700",
                "--workdir","/workspace","--entrypoint","/bin/sh",
                self.plan["image_id"],"-c",guard+'umask 077; /bin/tar --extract --file=- --no-same-owner --no-same-permissions && '+self._index_setup(index)+scratch+'exec "$@" < /dev/null',
                "kikiops-check",*check["argv"]]

    def cleanup(self,name):
        try:
            p=subprocess.run([*self.prefix,"container","rm","--force","--volumes",name],
                             env=self.env,stdin=subprocess.DEVNULL,capture_output=True,timeout=20,check=False)
            return p.returncode==0 or b"No such container" in p.stderr
        except (OSError,subprocess.TimeoutExpired):
            return False

    def _stop(self, process, name):
        stopped=False
        try:
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            process.wait(timeout=3)
            stopped=True
        except (OSError,subprocess.TimeoutExpired):pass
        removed=self.cleanup(name)
        return stopped and removed

    def run(self, source, check, *, name, index=None, stop=None):
        tail=bytearray();p=None;starting=False;keep=check.get("output_bytes",TAIL_BYTES)
        try:
            # A private regular file avoids blocking controller writes to a pipe
            # before the process timeout begins. Docker owns the inherited fd.
            with tempfile.TemporaryFile(dir=self.root) as archive:
                with self.packing:
                    if stop is not None and stop.is_set():raise Stopped()
                    self._archive(source,archive,index=index)
                if stop is not None and stop.is_set():raise Stopped()
                starting=True
                p=subprocess.Popen(self.command(name,source,check,index=index),env=self.env,stdin=archive,
                                   stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
        except (OSError,ValueError,tarfile.TarError):
            # Even closing the archive can fail after a successful spawn.
            # Never report cleanup merely because startup did not complete.
            cleaned=True if p is None else self._stop(p,name)
            if p is not None and p.stdout is not None:p.stdout.close()
            return {"status":"blocked","exit_code":None,"output_tail":"","detail":"Private snapshot transfer or local executor unavailable","cleanup_confirmed":cleaned}
        except BaseException as exc:
            # Stopped while packing: no container was ever requested.
            exc.cleanup_confirmed=not starting
            raise
        def drain():
            with p.stdout:
                while True:
                    chunk=p.stdout.read(8192)
                    if not chunk:break
                    tail.extend(chunk)
                    if len(tail)>keep:del tail[:-keep]
        thread=threading.Thread(target=drain,daemon=True);thread.start()
        try:
            code=_finish(p,check["timeout_seconds"],stop)
        except BaseException as exc:
            cleaned=self._stop(p,name)
            thread.join(timeout=2)
            if isinstance(exc,subprocess.TimeoutExpired):
                return {"status":"timeout" if cleaned else "blocked","exit_code":None,
                        "output_tail":tail.decode(errors="replace"),
                        "detail":"Timeout; stopped container" if cleaned else "Container cleanup unconfirmed; stop validation",
                        "cleanup_confirmed":cleaned}
            # The caller may forget this container only if it is certainly gone.
            exc.cleanup_confirmed=cleaned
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
