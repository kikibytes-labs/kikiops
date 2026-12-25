"""Opt-in exact revision acquisition in private disposable Git storage."""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import replace
import os
import resource
import signal
from pathlib import Path
import subprocess
import tempfile

from .config import REPO
from .github import SHA, IntakeError
from .store import private_state
from .host_security import storage_preflight


def local_git_env():
    """Local Git inspection must not lazily acquire missing remote objects."""
    env={k:os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL") if k in os.environ}
    env.update(GIT_ALLOW_PROTOCOL="",GIT_NO_LAZY_FETCH="1",GIT_TERMINAL_PROMPT="0",GIT_OPTIONAL_LOCKS="0",
               GIT_NO_REPLACE_OBJECTS="1")
    return env


def local_objects(project, revisions, *, complete_history=False):
    if not revisions or any(not isinstance(sha,str) or not SHA.fullmatch(sha) for sha in revisions):return False
    if complete_history:
        try:
            shallow=subprocess.run(["git","-C",str(project.path),"rev-parse","--is-shallow-repository"],
                                   capture_output=True,timeout=30,check=False,env=local_git_env())
        except (OSError,subprocess.TimeoutExpired):
            return False
        if shallow.returncode or shallow.stdout.strip()!=b"false":
            return False
    for sha in revisions:
        try:
            p = subprocess.run(["git","-C",str(project.path),"rev-parse","--verify",sha+"^{commit}"],
                               capture_output=True,timeout=30,check=False,env=local_git_env())
        except (OSError,subprocess.TimeoutExpired):
            return False
        if p.returncode or p.stdout.decode(errors="replace").strip()!=sha:
            return False
    if complete_history:
        # Non-shallow alone does not establish a complete object graph. Reject
        # mechanisms that can conceal missing objects, then traverse connectivity
        # without reading blob contents, contacting remotes or logging paths.
        try:
            paths=subprocess.run(["git","-C",str(project.path),"rev-parse","--git-path","objects",
                                  "--git-path","info/grafts","--git-path","kikiops-index-only"],
                                 capture_output=True,timeout=30,check=False,env=local_git_env())
            if paths.returncode:return False
            locations=[Path(os.fsdecode(value)) for value in paths.stdout.splitlines()]
            if len(locations)!=3:return False
            objects,grafts,index=[p if p.is_absolute() else project.path/p for p in locations]
            if (grafts.exists() or grafts.is_symlink() or index.exists() or index.is_symlink()
                    or (objects/"info"/"alternates").exists() or any((objects/"pack").glob("*.promisor"))):
                return False
            config=subprocess.run(["git","-C",str(project.path),"config","--get-regexp",
                                   r"^(extensions\.partialclone|remote\..*\.promisor)$"],
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                  timeout=30,check=False,env=local_git_env())
            if config.returncode!=1:return False
            connected=subprocess.run(["git","-C",str(project.path),"fsck","--full","--connectivity-only",
                                      "--no-reflogs","--no-dangling",*revisions],
                                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                     timeout=120,check=False,env=local_git_env())
            if connected.returncode:return False
        except (OSError,ValueError,subprocess.TimeoutExpired):return False
    return True


MAX_COMMIT_PACK = 4*1024*1024


def _commit_limit():
    resource.setrlimit(resource.RLIMIT_FSIZE,(MAX_COMMIT_PACK,MAX_COMMIT_PACK))


def fetch_commits(folder, repository, revisions, *, limit):
    """Read exact raw commits only: no trees, files or history, in disposable storage."""
    with tempfile.TemporaryDirectory(prefix="commits-",dir=folder) as tmp:
        path=Path(tmp)/"objects.git"
        fetch_exact(path,repository,revisions,commits_only=True)
        found=[]
        for sha in revisions:
            p=subprocess.run(["git","-C",str(path),"cat-file","commit",sha],capture_output=True,timeout=30,
                             check=False,env=local_git_env())
            if p.returncode or not 0<len(p.stdout)<=limit:raise ValueError("Exact bounded commit unavailable")
            found.append(p.stdout)
        return found


def fetch_exact(directory, repository, revisions, *, commits_only=False, borrow=None):
    """No managed checkout writes, local/global credential config or remote ref writes."""
    if not REPO.fullmatch(repository) or not revisions or any(not SHA.fullmatch(s) for s in revisions):
        raise ValueError("Exact allowlisted owner/repo and commit SHAs required")
    env={k:os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL") if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,GIT_TERMINAL_PROMPT="0",
               GH_PROMPT_DISABLED="1",GIT_OPTIONAL_LOCKS="0")
    common=["git","-c","core.hooksPath="+os.devnull,"-c","protocol.allow=never",
            "-c","protocol.https.allow=always","-c","http.followRedirects=false",
            "-c","credential.helper=","-c","credential.helper=!gh auth git-credential"]
    commands=[[*common,"init","--bare","--template=",str(directory)],
              [*common,"-C",str(directory),"fetch","--no-tags","--no-write-fetch-head",
               "--no-recurse-submodules","--no-auto-maintenance","--quiet",
               *(["--depth=1","--filter=tree:0"] if commits_only else []),
               "https://github.com/"+repository+".git",*revisions]]
    for index,command in enumerate(commands):
        if index and borrow is not None:
            # Read-only object lending avoids downloading history that is already here.
            lent=subprocess.run(["git","-C",str(borrow),"rev-parse","--path-format=absolute","--git-path","objects"],
                                capture_output=True,timeout=30,check=True,env=local_git_env()).stdout
            (Path(directory)/"objects"/"info"/"alternates").write_bytes(lent)
        try:
            with subprocess.Popen(command,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE,start_new_session=True,
                                  preexec_fn=_commit_limit if commits_only else None) as p:
                try:
                    _,stderr=p.communicate(timeout=120)
                except BaseException:
                    try:
                        os.killpg(p.pid,signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    p.wait()
                    raise
        except (OSError,subprocess.TimeoutExpired):
            raise IntakeError("Exact revision read unavailable or timed out; no retry") from None
        if p.returncode:
            error=stderr.decode(errors="replace").lower()
            if any(word in error for word in ("rate limit","http 429","quota")):
                raise IntakeError("Revision read quota/rate limit; stop without retry",quota=True)
            raise IntakeError("Exact revision read failed; inspect repository access and revision availability")


@contextmanager
def prepared_project(project, state, revisions, *, complete_history=False, fetch=fetch_exact):
    revisions=list(dict.fromkeys(revisions))
    if not revisions or any(not isinstance(s,str) or not SHA.fullmatch(s) for s in revisions):
        raise ValueError("Exact commit SHAs required")
    if local_objects(project,revisions,complete_history=complete_history):
        yield project
        return
    if not project.fetch_missing_revisions or not project.repository:
        raise ValueError("Required local Git object unavailable; prepare the exact revision")
    # Reachable history has no known byte bound. This catches an already-full
    # state volume; it is not a hard cap on the optional remote acquisition.
    storage_preflight(private_state(state))
    # Fresh bare repository, no checkout, no hooks, no shallow/partial fetch.
    with tempfile.TemporaryDirectory(prefix="revision-",dir=private_state(state)) as tmp:
        path=Path(tmp)/"objects.git"
        fetch(path,project.repository,revisions)
        isolated=replace(project,path=path)
        if not local_objects(isolated,revisions,complete_history=complete_history):
            raise ValueError("Revision read did not provide all exact commits")
        yield isolated
