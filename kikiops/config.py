from __future__ import annotations
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROLES = ("reviewer", "correctness", "performance", "maintenance")
NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
REPO = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*/[a-zA-Z0-9][a-zA-Z0-9_.-]*$")

@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    repository: str | None
    base: str
    roles: tuple[str, ...]

@dataclass(frozen=True)
class Config:
    state: Path
    projects: dict[str, Project]
    max_jobs: int
    timeout: int
    poll_seconds: int
    live_analysis: bool
    extra_skills: dict[str, str] = field(default_factory=dict)

def integer(value, lo, hi, name):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    return value

def load(path: Path) -> Config:
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be an object")
    state = Path(raw.get("state", "~/.local/state/kikiops")).expanduser().resolve()
    home = Path(__file__).resolve().parent.parent
    if state == home or home in state.parents:
        raise ValueError("State must live outside the KikiOps source directory")
    enabled = raw.get("live_analysis", False)
    if type(enabled) is not bool:
        raise ValueError("live_analysis must be a boolean")
    projects = {}
    for item in raw.get("projects", []):
        name = item["name"]
        repo = item.get("repository")
        base = item.get("base", "main")
        roles = tuple(item.get("roles", ROLES))
        root = Path(item["path"]).expanduser().resolve()
        if not NAME.fullmatch(name) or name in projects:
            raise ValueError("Invalid or duplicate project name")
        if repo is not None and not REPO.fullmatch(repo):
            raise ValueError("Repository must be owner/name")
        if not isinstance(base, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,127}", base) or ".." in base:
            raise ValueError("Invalid base branch")
        if not roles or any(x not in ROLES for x in roles):
            raise ValueError("Invalid role")
        if root == state or state in root.parents or root in state.parents:
            raise ValueError("Project and controller state must not overlap")
        projects[name] = Project(name, root, repo, base, roles)
    extra = {}
    custom = raw.get("include_generic_skills", {})
    if custom:
        if raw.get("generic_skills_reviewed") is not True or not isinstance(custom,dict):
            raise ValueError("Explicit owner review of original generic skills is required")
        local_dir = (path.expanduser().resolve().parent / "skills").resolve()
        for role, filename in custom.items():
            if role not in ROLES or not isinstance(filename,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\.md",filename):
                raise ValueError("Generic skill must be a named Markdown file in the local skills directory")
            target = (local_dir / filename).resolve()
            if target.parent != local_dir or home in target.parents or any(p.path in target.parents for p in projects.values()):
                raise ValueError("Skills must stay outside source and managed projects")
            if target.stat().st_size > 32_000:
                raise ValueError("Skill exceeds size limit")
            extra[role] = target.read_text(encoding="utf-8")
    return Config(state, projects, integer(raw.get("max_jobs", 5), 1, 100, "max_jobs"),
                  integer(raw.get("timeout_seconds", 600), 10, 3600, "timeout_seconds"),
                  integer(raw.get("poll_seconds", 60), 5, 3600, "poll_seconds"), enabled, extra)

def skill(role: str, extra: dict[str,str] | None = None) -> str:
    if role not in ROLES:
        raise ValueError("Unknown role")
    built_in = (Path(__file__).parent / "skills" / f"{role}.md").read_text()
    return built_in + ("\n\nOwner-reviewed generic extension:\n" + extra[role] if extra and role in extra else "")
