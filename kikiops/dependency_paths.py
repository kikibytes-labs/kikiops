"""Shared conservative dependency-path classification; not a complete dependency graph."""
from pathlib import PurePosixPath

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

# Case-insensitive recognition also protects paths on case-folding filesystems.
_NAMES={name.casefold():value for name,value in FILES.items()}
_NAMES.update({"settings.gradle":("gradle","manifest"),"settings.gradle.kts":("gradle","manifest"),
               "gradle.properties":("gradle","manifest"),"environment.yml":("conda","manifest"),
               "environment.yaml":("conda","manifest"),"conda-lock.yml":("conda","lock"),
               "pnpm-workspace.yaml":("node","manifest"),"lerna.json":("node","manifest"),
               "rush.json":("node","manifest"),"workspace.json":("node","manifest"),
               "directory.build.props":("dotnet","manifest"),"directory.build.targets":("dotnet","manifest"),
               "global.json":("dotnet","manifest"),"nuget.config":("dotnet","manifest")})

def classify(path):
    parts=PurePosixPath(path).parts
    name=parts[-1].casefold() if parts else ""
    if name in _NAMES:return _NAMES[name]
    if (name.startswith(("requirements","constraints")) or any(x.casefold() in ("requirements","constraints") for x in parts[:-1])) and name.endswith((".txt",".in")):
        return "python","requirements"
    if name.endswith((".csproj",".fsproj",".vbproj")):return "dotnet","manifest"
    return None

