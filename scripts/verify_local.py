"""Verify trusted public source locally; no hosted CI or dependency downloads.

Run from any directory with Python 3.12+. Optional wheel smoke uses only
already-installed packaging tools. This is not an OS sandbox: execute only
trusted source and tests on an isolated local host.
"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parent.parent

def run(args, *, cwd=ROOT, env=None, timeout=180):
    print("+", " ".join(str(x) for x in args[:3]),flush=True)
    subprocess.run(args,cwd=cwd,env=env,check=True,timeout=timeout)

LIST_TESTS="""import unittest
def flat(suite):
    for test in suite:
        if isinstance(test,unittest.TestSuite):yield from flat(test)
        else:yield test.id()
print(*flat(unittest.defaultTestLoader.discover('tests')),sep='\\n')"""

def run_tests(env,*,workers):
    """Every discovered test exactly once, two per process so that none can affect the rest."""
    env={**env,"PYTHONPATH":"tests"}
    listed=subprocess.run([sys.executable,"-c",LIST_TESTS],cwd=ROOT,env=env,check=True,timeout=180,capture_output=True,text=True)
    names=listed.stdout.split()
    if not names or len(names)!=len(set(names)) or any("_FailedTest" in n for n in names):raise ValueError("Test discovery failed")
    print(f"+ {len(names)} tests in {workers} parallel workers",flush=True)
    def shard(pair):
        try:p=subprocess.run([sys.executable,"-m","unittest",*pair],cwd=ROOT,env=env,timeout=900,capture_output=True,text=True)
        except subprocess.TimeoutExpired:return False,0,f"Timed out: {' '.join(pair)}"
        return p.returncode==0,sum(int(l.split()[1]) for l in p.stderr.splitlines() if l.startswith("Ran ")),p.stderr
    with ThreadPoolExecutor(workers) as pool:results=list(pool.map(shard,[names[i:i+2] for i in range(0,len(names),2)]))
    for passed,_,output in results:
        if not passed:print(output[-5000:])
    ran=sum(count for _,count,_ in results);failed=sum(not passed for passed,_,_ in results)
    print(f"+ {ran} of {len(names)} tests ran; {failed} group(s) failed",flush=True)
    if failed or ran!=len(names):raise ValueError("The full test suite did not pass")

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel",action="store_true",help="Additionally build/install a wheel using existing local tools and no index")
    parser.add_argument("--workers",type=int,default=min(8,os.cpu_count() or 1),help="Tests to run side by side")
    args=parser.parse_args(argv)
    if args.workers<1:raise ValueError("At least one worker is required")
    if sys.version_info<(3,12):raise ValueError("Python 3.12 or newer is required")
    os.umask(0o077)
    manifest=(ROOT/"public-manifest.txt").read_text().splitlines()
    packages=[p.split("/")[0] for p in manifest if p.endswith("/__main__.py") and p.count("/")==1]
    if len(packages)!=1:raise ValueError("Expected one public Python entrypoint")
    package=packages[0]
    env={key:os.environ[key] for key in ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL","TERM") if key in os.environ}
    env["PYTHONDONTWRITEBYTECODE"]="1"
    env["PIP_NO_INDEX"]="1"
    env["PIP_CONFIG_FILE"]=os.devnull
    env["PIP_DISABLE_PIP_VERSION_CHECK"]="1"
    run([sys.executable,"scripts/check_public.py","--worktree"],env=env)
    run_tests(env,workers=args.workers)
    run([sys.executable,"-m",package,"--help"],env=env)
    with tempfile.TemporaryDirectory(prefix="public-local-verify-") as d:
        tmp=Path(d)
        node=shutil.which("node",path=env.get("PATH"))
        if node:
            html=(ROOT/package/"dashboard.html").read_text()
            js=tmp/"dashboard.js";js.write_text(html.split("<script>",1)[1].split("</script>",1)[0])
            run([node,"--check",str(js)],env=env)
        else:print("Optional JavaScript syntax check skipped: Node.js not installed")
        if args.wheel:
            stage=tmp/"source";stage.mkdir();wheels=tmp/"wheels";wheels.mkdir()
            target=tmp/"installed"
            # Strict guard above checked manifest paths; additionally fail closed on
            # symlinks or escapes at the time we copy. Never include local state.
            for name in manifest:
                source=ROOT/name
                if source.is_symlink() or not source.is_file() or ROOT not in source.resolve().parents:
                    raise ValueError("Invalid manifest source path")
                dest=stage/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,dest)
            run([sys.executable,"-m","pip","wheel","--no-index","--no-deps","--no-build-isolation",
                 "-w",str(wheels),str(stage)],cwd=tmp,env=env)
            files=list(wheels.glob("*.whl"))
            if len(files)!=1:raise ValueError("Expected exactly one built wheel")
            with zipfile.ZipFile(files[0]) as archive:
                names=set(archive.namelist())
                if package+"/dashboard.html" not in names:raise ValueError("Missing dashboard package data")
                for name in names:
                    if name.startswith(package+"/") and name not in manifest:
                        raise ValueError("Unexpected packaged source path")
            run([sys.executable,"-m","pip","install","--no-index","--no-deps","--target",str(target),str(files[0])],
                cwd=tmp,env=env)
            run([sys.executable,"-m",package,"--help"],cwd=tmp,env=env|{"PYTHONPATH":str(target)})
            # A help invocation does not exercise packaged role instructions,
            # proposal/reviewer handoffs or durable task execution. Run the
            # disposable simulation from outside source using the installed wheel.
            run([sys.executable,"-m",package,"pilot"],cwd=tmp,env=env|{"PYTHONPATH":str(target)})
    print("Local verification passed. No hosted CI, live agent or package-index request was started by this verifier.")
    return 0

if __name__=="__main__":
    try:raise SystemExit(main())
    except (ValueError,OSError,subprocess.SubprocessError) as exc:
        print(f"Local verification incomplete ({type(exc).__name__}). Inspect the trusted local output.",file=sys.stderr)
        raise SystemExit(1)
