"""Read-only, exact-revision dependency inventory. Never run a package manager."""
from __future__ import annotations
from pathlib import PurePosixPath
from .github import SHA
from .runner import git

# Manifest names are heuristic scope indicators, not proof of runtime usage or
# authoritative package resolution. Include widely used ecosystem variants.
FILES={
    "package.json":("node","manifest"),"package-lock.json":("node","lock"),
    "npm-shrinkwrap.json":("node","lock"),"yarn.lock":("node","lock"),
    "pnpm-lock.yaml":("node","lock"),"bun.lock":("node","lock"),"bun.lockb":("node","lock"),
    "pyproject.toml":("python","manifest"),"setup.py":("python","manifest"),
    "setup.cfg":("python","manifest"),"Pipfile":("python","manifest"),
    "Pipfile.lock":("python","lock"),"poetry.lock":("python","lock"),"uv.lock":("python","lock"),
    "pubspec.yaml":("dart","manifest"),"pubspec.lock":("dart","lock"),
    "pom.xml":("maven","manifest"),"build.gradle":("gradle","manifest"),
    "build.gradle.kts":("gradle","manifest"),"gradle.lockfile":("gradle","lock"),
    "libs.versions.toml":("gradle","manifest"),"go.mod":("go","manifest"),"go.sum":("go","checksum"),
    "Cargo.toml":("rust","manifest"),"Cargo.lock":("rust","lock"),
    "Gemfile":("ruby","manifest"),"Gemfile.lock":("ruby","lock"),
    "composer.json":("php","manifest"),"composer.lock":("php","lock"),
    "Package.swift":("swift","manifest"),"Package.resolved":("swift","lock"),
    "Podfile":("cocoapods","manifest"),"Podfile.lock":("cocoapods","lock"),
    "Directory.Packages.props":("dotnet","manifest"),"packages.lock.json":("dotnet","lock"),
    "packages.config":("dotnet","manifest"),"deno.json":("deno","manifest"),
    "deno.jsonc":("deno","manifest"),"deno.lock":("deno","lock"),
}

def classify(path):
    name=PurePosixPath(path).name
    if name in FILES:return FILES[name]
    if name.startswith("requirements") and name.endswith((".txt",".in")):return "python","requirements"
    if name.endswith((".csproj",".fsproj",".vbproj")):return "dotnet","manifest"
    return None

def _paths(data):
    if len(data)>8_000_000:raise ValueError("Dependency inventory exceeds path bound; narrow manually")
    try:paths=data.decode("utf-8").split("\0")
    except UnicodeError:raise ValueError("Non-UTF-8 repository paths require manual review") from None
    if paths[-1]!="":raise ValueError("Incomplete Git path listing")
    return paths[:-1]

def _exact(project,sha):
    if not isinstance(sha,str) or not SHA.fullmatch(sha):
        raise ValueError("Explicit full local commit SHA required")
    if git(project.path,"rev-parse",sha+"^{commit}").decode().strip()!=sha:
        raise ValueError("Local commit SHA mismatch")

def inventory(project,head,base=None):
    _exact(project,head)
    if base is not None:_exact(project,base)
    existing=set(_paths(git(project.path,"ls-tree","-r","--name-only","-z",head)))
    changed=set(_paths(git(project.path,"diff","--no-ext-diff","--no-textconv","--no-renames","--name-only","-z",base,head,"--"))) if base else set()
    files=[]
    for path in sorted(existing|changed):
        kind=classify(path)
        if kind:
            files.append({"path":path,"ecosystem":kind[0],"kind":kind[1],
                          "present_at_head":path in existing,"changed":path in changed})
    if len(files)>1000:raise ValueError("Dependency inventory exceeds manifest bound; narrow manually")
    return {"project":project.name,"head":head,"base":base,"files":files,
            "changed_other_files":len(changed-{r["path"] for r in files}),
            "risk":"UNASSESSED","verdict":"manual_dependency_review_required",
            "checks":["Inspect actual direct and transitive dependency/lockfile diff and source usage",
                      "Verify upstream release notes, advisories, provenance and supported SDK/peer constraints",
                      "Determine behavior, runtime and supply-chain impact; verify exact-candidate tests and CI requirements"],
            "package_manager_executed":False,"network_accessed":False,"merge_authorized":False}
