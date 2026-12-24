"""Prepare an explicitly opt-in local LaunchAgent; never install or start it."""
from __future__ import annotations
import os
from pathlib import Path
import plistlib
import shutil
import sys
from .store import private_state
from .config import live_providers_authorized, selected_providers

LABEL = "com.kikiops.controller"


def build_plan(config, config_path, *, source, python, tool_paths):
    if not (config.background_enabled and live_providers_authorized(config)):
        raise ValueError("Background service and existing allowance must be explicitly enabled")
    source = Path(source).resolve()
    config_path = Path(config_path).expanduser().absolute()
    if config_path.is_symlink() or not config_path.is_file() or config_path.stat().st_mode & 0o077:
        raise ValueError("Service configuration must be a private regular file")
    config_path = config_path.resolve()
    roots = [source, config.state.resolve(), *(p.path.resolve() for p in config.projects.values())]
    if any(config_path == root or root in config_path.parents for root in roots):
        raise ValueError("Service configuration must be outside source, state and managed repositories")
    python = Path(python).absolute()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("Python executable unavailable")
    paths = [Path(p) for p in tool_paths]
    if any(not p.is_absolute() for p in paths):
        raise ValueError("Absolute CLI paths required")
    state = private_state(config.state.resolve())
    for name in ("controller.stdout.log", "controller.stderr.log"):
        path = state / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_mode & 0o077)):
            raise ValueError("Service log path must be private and regular")
    path_env = os.pathsep.join(dict.fromkeys([*(str(p.parent) for p in paths),
                                             str(python.parent), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    return {
        "Label": LABEL,
        "ProgramArguments": [str(python), "-m", "kikiops", "--config", str(config_path),
                             "run", "--live", "--watch", "--sync", "--background"],
        "WorkingDirectory": str(source),
        "EnvironmentVariables": {"PATH": path_env},
        "StandardOutPath": str(state / "controller.stdout.log"),
        "StandardErrorPath": str(state / "controller.stderr.log"),
        "Umask": 0o077,
        "RunAtLoad": True,
        "KeepAlive": False,
    }


def save_plan(config, config_path):
    if sys.platform != "darwin":
        raise ValueError("Generate this service plan on the intended macOS host")
    paths = [shutil.which(name) for name in ("git", "gh", *sorted(selected_providers(config)))]
    if not all(paths):
        raise ValueError("Git, GitHub CLI and all configured agent CLIs must be available on this host")
    plan = build_plan(config, config_path, source=Path(__file__).resolve().parent.parent,
                      python=sys.executable, tool_paths=paths)
    data = plistlib.dumps(plan, sort_keys=True)
    path = config.state / (LABEL + ".plist")
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_mode & 0o077)):
        raise ValueError("Existing service plan is not private and regular")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if path.read_bytes() != data:
            raise ValueError("Existing service plan differs; inspect and remove it explicitly")
    else:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    return path
