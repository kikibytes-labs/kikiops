#!/usr/bin/env python3
"""Check only staged blobs or an explicit public source manifest; no network."""
from pathlib import Path
import argparse
import subprocess
import sys

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from kikiops.privacy import findings

MANIFEST="public-manifest.txt"

def valid_path(path):
    p=Path(path)
    return bool(path) and not p.is_absolute() and p.as_posix()==path and all(part not in (".","..") for part in p.parts)

def forbidden_path(path):
    parts=Path(path).parts
    leaf=parts[-1].lower() if parts else ""
    blocked_dirs={"state","logs","private","secrets","credentials","proposals","drafts","receipts","snapshots","reports","backups","validation","local-skills","worktrees","__pycache__",".git"}
    blocked_suffixes=(".sqlite",".sqlite3",".db",".log",".patch",".diff",".zip",".tar",".tar.gz",".pem",".key",".p12",".pfx",".jks",".keystore",".kdbx",".secret",".gpg",".pgp",".age",".local.json",".local.md")
    return any(part.lower() in blocked_dirs or part.lower().startswith((".env","revision-","validation-",".kspbackup-")) for part in parts) or leaf in {"config.json","publisher.json","merge-policy.json","private-denylist.txt","com.kikiops.controller.plist"} or leaf.endswith(blocked_suffixes)

def git(*args):
    return subprocess.run(["git","-C",str(ROOT),*args],check=True,capture_output=True).stdout

def parse_manifest(raw):
    paths=raw.decode("utf-8").splitlines()
    if not paths or len(paths)!=len(set(paths)) or not all(valid_path(p) for p in paths):
        raise ValueError("Invalid public manifest")
    return set(paths)

def scan(path,raw,approved,denylist=()):
    if path not in approved or not valid_path(path) or forbidden_path(path):
        return ["unlisted-public-path"]
    if len(raw)>400_000 or b"\0" in raw:
        return ["non-text-or-oversized"]
    raw.decode("utf-8")
    hits=findings(raw)
    lowered=raw.lower()
    if any(term.lower() in lowered for term in denylist):
        hits.append("local-sensitive-term")
    return hits

def main():
    p=argparse.ArgumentParser(); p.add_argument("--worktree",action="store_true")
    p.add_argument("--private-denylist",type=Path,help="Optional locally maintained text file of forbidden terms; never commit")
    a=p.parse_args()
    try:
        terms=()
        if a.private_denylist:
            terms=tuple(x.strip() for x in a.private_denylist.read_bytes().splitlines() if len(x.strip())>=3)
        if a.worktree:
            approved=parse_manifest((ROOT/MANIFEST).read_bytes())
            paths=sorted(approved)
            def read(name):
                f=ROOT/name
                if f.is_symlink() or not f.is_file() or ROOT not in f.resolve().parents:
                    raise ValueError("Unsafe public manifest path")
                return f.read_bytes()
        else:
            approved=parse_manifest(git("show",":"+MANIFEST))
            paths=[p.decode("utf-8") for p in git("diff","--cached","--name-only","--diff-filter=ACMRT","-z").split(b"\0") if p]
            def read(name):
                row=git("ls-files","-s","--",name)
                if not row.startswith((b"100644 ",b"100755 ")):
                    raise ValueError("Non-regular staged file")
                return git("show",":"+name)
        errors=[]
        for name in paths:
            if name not in approved or not valid_path(name) or forbidden_path(name):
                errors.append((name,["unlisted-public-path"]))
            else:
                flags=scan(name,read(name),approved,terms)
                if flags:errors.append((name,flags))
        for name,flags in errors:
            print(f"Blocked {name!r}: {', '.join(flags)}",file=sys.stderr)
        if errors:return 1
        print(f"Public guard passed for {len(paths)} file(s). Human provenance review still required.")
        return 0
    except (OSError,ValueError,subprocess.CalledProcessError,UnicodeError):
        print("Public guard failed closed: invalid path, file, manifest, or Git state.",file=sys.stderr)
        return 1
if __name__=="__main__":raise SystemExit(main())
