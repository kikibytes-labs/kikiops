from __future__ import annotations
import json
import os
import stat
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ROLES = ("reviewer", "correctness", "performance", "maintenance")
# A project uses security only if it lists it.
ROLES = (*DEFAULT_ROLES, "security")
PROVIDERS = ("codex", "claude")
DEFECT_POLICIES = ("behavior_preserving", "evidence_backed_proposals")
DEFAULT_SNAPSHOT_MB = 256
MAX_SNAPSHOT_MB = 2048
MAX_SNAPSHOT_FILES = 50_000
SKILL_FILES = {
    "reviewer": "independent-pr-risk-review.md",
    "correctness": "correctness-regression-audit.md",
    "performance": "measured-performance-bottleneck-audit.md",
    "maintenance": "behavior-preserving-code-maintenance.md",
    "security": "reachable-weakness-audit.md",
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
    role_providers: dict[str,str] = field(default_factory=dict)
    defect_policy: str = "behavior_preserving"
    max_snapshot_mb: int = DEFAULT_SNAPSHOT_MB
    max_snapshot_files: int = MAX_SNAPSHOT_FILES
    credential_review: Path | None = None
    integration_policy: Path | None = None
    autonomy_policy: Path | None = None

    def __post_init__(self):
        integer(self.max_snapshot_mb,1,MAX_SNAPSHOT_MB,"max_snapshot_mb")
        integer(self.max_snapshot_files,1,MAX_SNAPSHOT_FILES,"max_snapshot_files")

@dataclass(frozen=True)
class ProviderPolicy:
    allow_existing_subscription: bool = False
    paid_overage_disabled: bool = False
    isolated_host_acknowledged: bool = False
    max_turns: int = 12
    model: str | None = None

    def __post_init__(self):
        if self.model is not None and (not isinstance(self.model,str) or len(self.model)>80
                or not re.fullmatch(r"claude-[a-z]+-[0-9]+(?:-[0-9]+){1,2}",self.model)):
            raise ValueError("Explicit full Claude model ID required; aliases are not pins")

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
    providers: dict[str,ProviderPolicy] = field(default_factory=dict)

def provider_for(project,role):
    if role not in project.roles:raise ValueError("Role not allowlisted")
    name=project.role_providers.get(role,"codex")
    if name not in PROVIDERS:raise ValueError("Unknown agent adapter")
    return name

def selected_providers(config):
    return {provider_for(project,role) for project in config.projects.values() for role in project.roles}

def provider_authorized(config,name):
    if not config.live_analysis or name not in PROVIDERS:return False
    policy=config.providers.get(name)
    if policy is None:
        # Existing Codex-only configs retain their exact previous opt-in.
        return name=="codex" and config.allow_existing_chatgpt_usage
    return (policy.allow_existing_subscription is True and policy.paid_overage_disabled is True
            and policy.isolated_host_acknowledged is True)

def live_providers_authorized(config):
    names=selected_providers(config)
    return bool(names) and all(provider_authorized(config,name) for name in names)

def provider_policies(raw):
    if not isinstance(raw,dict) or any(name not in PROVIDERS for name in raw):
        raise ValueError("Provider policies must name known adapters")
    result={}
    permitted={"allow_existing_subscription","paid_overage_disabled","isolated_host_acknowledged","max_turns","model"}
    for name,item in raw.items():
        if not isinstance(item,dict) or set(item)-permitted or (name=="codex" and ({"max_turns","model"}&set(item))):
            raise ValueError("Invalid provider policy; custom commands and credentials are not accepted")
        flags=[item.get(k,False) for k in ("allow_existing_subscription","paid_overage_disabled","isolated_host_acknowledged")]
        if any(type(flag) is not bool for flag in flags):raise ValueError("Provider approvals must be booleans")
        result[name]=ProviderPolicy(*flags,integer(item.get("max_turns",12),1,30,"provider max_turns"),item.get("model"))
    return result

def integer(value, lo, hi, name):
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    return value

def read_private(path: Path,limit: int)->bytes:
    """Bounded private regular file read; reject symlinks and special files."""
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except OSError:
        raise ValueError("Expected an owner-only regular private file") from None
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise ValueError("Expected an owner-only regular private file (0600)")
        with os.fdopen(fd,"rb",closefd=False) as f:contents=f.read(limit+1)
        if len(contents)>limit:raise ValueError("Private file exceeds size limit")
        return contents
    finally:os.close(fd)

def load(path: Path) -> Config:
    path=path.expanduser().absolute()
    home=Path(__file__).resolve().parent.parent
    resolved=path.resolve()
    if resolved==home or home in resolved.parents:
        raise ValueError("Operator config must stay outside public source")
    raw = json.loads(read_private(path,128_000))
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be an object")
    state = Path(raw.get("state", "~/.local/state/kikiops")).expanduser().resolve()
    if state == home or home in state.parents:
        raise ValueError("State must live outside the KikiOps source directory")
    enabled = raw.get("live_analysis", False)
    if type(enabled) is not bool:
        raise ValueError("live_analysis must be a boolean")
    allow_usage = raw.get("allow_existing_chatgpt_usage", False)
    providers=provider_policies(raw.get("providers",{}))
    live_proposals = raw.get("live_proposals", False)
    if type(allow_usage) is not bool or type(live_proposals) is not bool:
        raise ValueError("Live usage and proposal options must be booleans")
    if live_proposals and not enabled:
        raise ValueError("Live proposals also require live analysis")
    background_enabled = raw.get("background_enabled", False)
    if type(background_enabled) is not bool or (background_enabled and not enabled):
        raise ValueError("Background service requires explicit live analysis and existing allowance opt-in")
    local_queue = raw.get("local_validation_queue_enabled",False)
    if type(local_queue) is not bool:
        raise ValueError("local_validation_queue_enabled must be a boolean")
    config_dir=path.expanduser().resolve().parent
    projects = {}
    for item in raw.get("projects", []):
        name = item["name"]
        repo = item.get("repository")
        base = item.get("base", "main")
        roles = tuple(item.get("roles", DEFAULT_ROLES))
        root = Path(item["path"]).expanduser().resolve()
        if not NAME.fullmatch(name) or name in projects:
            raise ValueError("Invalid or duplicate project name")
        if repo is not None and not REPO.fullmatch(repo):
            raise ValueError("Repository must be owner/name")
        if not isinstance(base, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,127}", base) or ".." in base:
            raise ValueError("Invalid base branch")
        if not roles or any(x not in ROLES for x in roles):
            raise ValueError("Invalid role")
        if root==resolved or root in resolved.parents:
            raise ValueError("Operator config must stay outside managed projects")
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
        role_providers=item.get("role_providers",{})
        if (not isinstance(role_providers,dict) or any(role not in roles or not isinstance(provider,str)
                or provider not in PROVIDERS for role,provider in role_providers.items())):
            raise ValueError("Role providers must map allowlisted roles to known adapters")
        defect_policy=item.get("defect_policy","behavior_preserving")
        if (defect_policy not in DEFECT_POLICIES or
                (defect_policy=="evidence_backed_proposals" and ("reviewer" not in roles or not set(roles)-{"reviewer"}))):
            raise ValueError("Invalid defect policy or missing separate reviewer/author role")
        review_name=item.get("credential_review")
        review_path=None
        if review_name is not None:
            if (not isinstance(review_name,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\.json",review_name)
                    or review_name==path.name):
                raise ValueError("Credential review must be a named private sibling JSON file")
            review_path=config_dir/review_name
        integration_name=item.get("integration_policy")
        integration_path=None
        if integration_name is not None:
            if (not isinstance(integration_name,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\.json",integration_name)
                    or integration_name in (path.name,plan_name,review_name) or plan_path is None or "reviewer" not in roles):
                raise ValueError("Integration policy must be a distinct private sibling JSON file with validation configured")
            integration_path=config_dir/integration_name
        autonomy_name=item.get("autonomy_policy")
        autonomy_path=None
        if autonomy_name is not None:
            if (not isinstance(autonomy_name,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\.json",autonomy_name)
                    or autonomy_name in (path.name,plan_name,review_name,integration_name) or integration_path is None
                    or defect_policy!="evidence_backed_proposals"):
                raise ValueError("Autonomy policy must be a distinct private sibling JSON file with integration and defect policies configured")
            autonomy_path=config_dir/autonomy_name
        projects[name] = Project(name, root, repo, base, roles, issue_label, issue_role, issue_priority, fetch_missing, plan_path,role_providers,defect_policy,
                                 item.get("max_snapshot_mb",DEFAULT_SNAPSHOT_MB),item.get("max_snapshot_files",MAX_SNAPSHOT_FILES),review_path,integration_path,autonomy_path)
    for project in projects.values():
        for plan in (project.validation_plan,project.credential_review,project.integration_policy,project.autonomy_policy):
            if plan is None:continue
            roots=[home,state,*(p.path for p in projects.values())]
            if plan.is_symlink() or any(root==plan.resolve() or root in plan.resolve().parents for root in roots):
                raise ValueError("Private review/validation plan must remain outside source, state and all managed repositories")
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
            target=local_dir/filename
            resolved_target=target.resolve()
            if resolved_target.parent != local_dir or home in resolved_target.parents or any(p.path in resolved_target.parents for p in projects.values()):
                raise ValueError("Skills must stay outside source and managed projects")
            extra[role]=read_private(target,32_000).decode("utf-8")
    cfg=Config(state, projects, integer(raw.get("max_jobs", 5), 1, 100, "max_jobs"),
                  integer(raw.get("timeout_seconds", 600), 10, 3600, "timeout_seconds"),
                  integer(raw.get("poll_seconds", 60), 5, 3600, "poll_seconds"), enabled, extra, allow_usage,
                  integer(raw.get("daily_max_jobs", 5), 1, 100, "daily_max_jobs"), live_proposals, background_enabled,
                  local_queue,integer(raw.get("daily_max_local_jobs",2),1,200,"daily_max_local_jobs"),providers)
    if background_enabled and not live_providers_authorized(cfg):
        raise ValueError("Background service requires explicit approval for every configured agent provider")
    return cfg

def skill(role: str, extra: dict[str,str] | None = None) -> str:
    if role not in ROLES:
        raise ValueError("Unknown role")
    built_in = (Path(__file__).parent / "skills" / SKILL_FILES[role]).read_text()
    return built_in + ("\n\nOwner-reviewed generic extension:\n" + extra[role] if extra and role in extra else "")
