"""Privacy-minimized host observations and storage checks; never grant authority."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

STORAGE_RESERVE_BYTES = 64*1024*1024


class StorageUnavailable(ValueError):
    """Host capacity is insufficient/unknown; the controller must stop dispatch."""


def boot_id():
    """This start of the machine, or an empty text where the kernel does not tell."""
    try:return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:return ""


def storage_preflight(path, *, required_bytes=0, allocation_units=0):
    """Check the destination filesystem, including allocation slack and reserve.

    This is an observation, not a reservation/quota. Another process can consume
    space afterwards; callers must still fail closed on write/cleanup errors.
    """
    try:
        free=shutil.disk_usage(path).free
        filesystem=os.statvfs(path)
        block=max(4096,filesystem.f_frsize)
    except (OSError,ValueError,OverflowError):
        raise StorageUnavailable("Local storage availability could not be verified") from None
    needed=required_bytes+allocation_units*block+STORAGE_RESERVE_BYTES
    if filesystem.f_flag&os.ST_RDONLY or not os.access(path,os.W_OK|os.X_OK):
        raise StorageUnavailable("Local storage is not writable; inspect before retry")
    if type(free) is not int or free<needed:
        raise StorageUnavailable("Insufficient local storage; free space and retry explicitly")


def private_metadata(path,kind):
    """Inspect metadata only. Do not read configuration, databases or keys."""
    try:info=Path(path).expanduser().lstat()
    except FileNotFoundError:return "missing"
    except OSError:return "unknown"
    expected=stat.S_ISDIR if kind=="directory" else stat.S_ISREG
    return "private" if expected(info.st_mode) and info.st_uid==os.getuid() and info.st_mode&0o077==0 else "unsafe"


def boot_encryption(*,platform=None,runner=subprocess.run):
    # fdesetup status is an observational macOS query: no sudo, password,
    # recovery-key, volume mutation or use of the owner's credentials.
    if (platform or sys.platform)!="darwin":return "unknown_non_macos"
    binary=Path("/usr/bin/fdesetup")
    if not binary.is_file() and runner is subprocess.run:return "unknown_unavailable"
    try:
        result=runner([str(binary),"status"],env={"PATH":"/usr/bin:/bin","LC_ALL":"C"},
                      stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=5,check=False)
    except (OSError,subprocess.TimeoutExpired):return "unknown_unavailable"
    if result.returncode!=0:return "unknown_unavailable"
    # Reject transitional or unfamiliar outputs rather than guessing.
    lines=[line.strip() for line in result.stdout.splitlines() if line.strip()]
    if lines==["FileVault is On."]:return "boot_filevault_reported_on"
    if lines==["FileVault is Off."]:return "boot_filevault_reported_off"
    return "unknown_or_transitioning"


def observe(state,*,check_filevault=False,config=None,tools=(),database,sidecars=(),source_root=None):
    root=Path(state).expanduser().absolute()
    root_status=private_metadata(root,"directory")
    if source_root is not None:
        try:
            resolved=root.resolve()
            source=Path(source_root).resolve()
            if resolved==source or source in resolved.parents:root_status="unsafe_source_overlap"
        except (OSError,RuntimeError):root_status="unknown"
    states=[private_metadata(root/name,"file") for name in (database,*sidecars)]
    if root_status=="unsafe" or root_status=="unsafe_source_overlap" or "unsafe" in states:
        verdict="unsafe_private_storage"
    elif root_status!="private" or states[0]!="private" or "unknown" in states:
        verdict="not_verified"
    else:verdict="private_permissions_observed"
    report={
        "python_supported":sys.version_info>=(3,12),
        "host_platform":sys.platform,
        "non_root_account_observed":os.getuid()!=0 and os.getgid()!=0,
        "state_directory":root_status,
        "database":states[0],
        "database_sidecars":"unsafe" if "unsafe" in states[1:] else "unknown" if "unknown" in states[1:] else "no_insecure_observed",
        "storage_permissions":verdict,
        "boot_encryption":boot_encryption() if check_filevault else "not_checked",
        "state_volume_encryption":"manual_verification_required",
        "backup_recovery":"manual_verification_required",
        "tools_present":{name:bool(shutil.which(name)) for name in tools},
        "remote_requests":0,
        "model_calls":0,
        "live_authorized":False,
        "decision":"manual_verification_required",
    }
    if config is not None:
        path=Path(config).expanduser().absolute()
        status=private_metadata(path,"file")
        if source_root is not None:
            try:
                r=path.resolve();src=Path(source_root).resolve()
                if r==src or src in r.parents:status="unsafe_source_overlap"
            except (OSError,RuntimeError):status="unknown"
        report["operator_config"]=status
        report["separate_account_credential_control"]="manual_verification_required"
        report["execution_isolation"]="manual_verification_required"
        report["actual_required_ci"]="manual_verification_required"
        report["existing_allowance_entitlement"]="manual_verification_required"
    return report
