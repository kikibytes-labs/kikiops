from __future__ import annotations
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROLES = ("reviewer", "correctness", "performance", "maintenance")
SKILL_FILES = {
    "reviewer": "independent-pr-risk-review.md",
    "correctness": "correctness-regression-audit.md",
    "performance": "measured-performance-bottleneck-audit.md",
    "maintenance": "behavior-preserving-code-maintenance.md",
}
NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
REPO = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*/[a-zA-Z0-9][a-zA-Z0-9_.-]*$")

@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    repository: str | None
    base: str
    roles: tuple[str, ...]
    issue_label: str | None = None
    issue_role: str = "correctness"
    issue_priority: str = "P2"
    fetch_missing_revisions: bool = False
    validation_plan: Path | None = None

@dataclass(frozen=True)
class Config:
    state: Path
    projects: dict[str, Project]
    max_jobs: int
    timeout: int
    poll_seconds: int
    live_analysis: bool
    extra_skills: dict[str, str] = field(default_factory=dict)
    allow_existing_chatgpt_usage: bool = False
    daily_max_jobs: int = 5
    live_proposals: bool = False
    background_enabled: bool = False
    local_validation_queue_enabled: bool = False
    daily_max_local_jobs: int = 2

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
    allow_usage = raw.get("allow_existing_chatgpt_usage", False)
    live_proposals = raw.get("live_proposals", False)
    if type(allow_usage) is not bool or type(live_proposals) is not bool:
        raise ValueError("Live usage and proposal options must be booleans")
    if live_proposals and not enabled:
        raise ValueError("Live proposals also require live analysis")
    background_enabled = raw.get("background_enabled", False)
    if type(background_enabled) is not bool or (background_enabled and not (enabled and allow_usage)):
        raise ValueError("Background service requires explicit live analysis and existing allowance opt-in")
    local_queue = raw.get("local_validation_queue_enabled",False)
    if type(local_queue) is not bool:
        raise ValueError("local_validation_queue_enabled must be a boolean")
    if local_queue and (path.is_symlink() or not path.is_file() or path.stat().st_mode&0o077):
        raise ValueError("Queued local execution requires private regular operator config")
    config_dir=path.expanduser().resolve().parent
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
        issue_label = item.get("issue_label")
        issue_role = item.get("issue_role", "correctness")
        issue_priority = item.get("issue_priority", "P2")
        if issue_label is not None:
            if not repo or not isinstance(issue_label,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _./:-]{0,63}",issue_label):
                raise ValueError("Issue intake requires an explicit label and GitHub repository")
            if issue_role not in roles or issue_role=="reviewer" or issue_priority not in ("P0","P1","P2","P3"):
                raise ValueError("Invalid issue intake role/priority")
        fetch_missing = item.get("fetch_missing_revisions",False)
        if type(fetch_missing) is not bool or (fetch_missing and not repo):
            raise ValueError("Revision read requires explicit opt-in and allowlisted repository")
        plan_name=item.get("validation_plan")
        plan_path=None
        if plan_name is not None:
            if (not isinstance(plan_name,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\.json",plan_name)
                    or plan_name==path.name or "reviewer" not in roles):
                raise ValueError("Validation plan must be a named private sibling JSON file for a reviewer project")
            plan_path=config_dir/plan_name
        projects[name] = Project(name, root, repo, base, roles, issue_label, issue_role, issue_priority, fetch_missing, plan_path)
    for project in projects.values():
        if project.validation_plan is not None:
            plan=project.validation_plan
            roots=[home,state,*(p.path for p in projects.values())]
            if plan.is_symlink() or any(root==plan.resolve() or root in plan.resolve().parents for root in roots):
                raise ValueError("Validation plan must remain outside source, state and all managed repositories")
    if local_queue and not any(p.validation_plan for p in projects.values()):
        raise ValueError("Queued local validation needs at least one private project plan")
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
                  integer(raw.get("poll_seconds", 60), 5, 3600, "poll_seconds"), enabled, extra, allow_usage,
                  integer(raw.get("daily_max_jobs", 5), 1, 100, "daily_max_jobs"), live_proposals, background_enabled,
                  local_queue,integer(raw.get("daily_max_local_jobs",2),1,20,"daily_max_local_jobs"))

def skill(role: str, extra: dict[str,str] | None = None) -> str:
    if role not in ROLES:
        raise ValueError("Unknown role")
    built_in = (Path(__file__).parent / "skills" / SKILL_FILES[role]).read_text()
    return built_in + ("\n\nOwner-reviewed generic extension:\n" + extra[role] if extra and role in extra else "")
