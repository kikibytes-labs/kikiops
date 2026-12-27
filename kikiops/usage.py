"""How much of each provider's plan is left, and which provider the next run may use.

Only percentages, window lengths and reset times are kept. What a provider has not
reported stays unknown and is never guessed.
"""
from __future__ import annotations

import json
import time

from .config import PROVIDERS, provider_authorized, provider_for

READ_AGAIN = 60


def store(queue, provider, windows):
    """Keep the latest report. A window it leaves out keeps its earlier value until that resets."""
    if not windows:return
    lengths = {w["minutes"] for w in windows}
    queue.control(f"usage:{provider}", json.dumps(windows+[w for w in known(queue, provider) if w["minutes"] not in lengths]))


def known(queue, provider):
    return [w for w in json.loads(queue.control(f"usage:{provider}") or "[]") if w["resets"] > time.time()]


def left(queue, provider):
    """The percentage left in the fullest window, or None when unknown."""
    return min((100-w["used"] for w in known(queue, provider)), default=None)


def resets(queue, provider, floor):
    """When every window with less than this left has started again."""
    return max((w["resets"] for w in known(queue, provider) if 100-w["used"] < floor), default=None)


def refresh(queue, config, read):
    """Ask Codex, the only one that answers without a run, once per run and at most once a minute otherwise."""
    if not provider_authorized(config, "codex"):return
    last = float(queue.control("usage_read") or 0)
    started = queue.db.execute("SELECT max(started) FROM usage").fetchone()[0] or 0
    if last > started and 0 <= time.time()-last < READ_AGAIN:return
    # A failed reading changes nothing: a low plan stays low until its reset.
    store(queue, "codex", read());queue.control("usage_read", str(time.time()))


def pick(queue, config, project, role, floor):
    """The configured provider, or an authorized one known to have enough left, or None."""
    own = provider_for(project, role);share = left(queue, own)
    if share is None or share >= floor:return own
    return next((name for name in PROVIDERS if name != own and provider_authorized(config, name)
                 and (left(queue, name) or 0) >= floor), None)


def shortage(queue, config, project, rules):
    """(provider, percentage left, reset time, percentage needed) while a plan is too low for new work, else None."""
    stop, finish = rules["usage_stop_percent"], rules["usage_finish_only_percent"]
    names = {pick(queue, config, project, role, stop) for role in project.roles}
    floor = stop if None in names else finish
    # Without a usable plan, the first one to reset ends the wait.
    names = [n for n in PROVIDERS if (provider_authorized(config, n) if None in names else n in names) and resets(queue, n, floor)]
    if not names:return None
    name = min(names, key=lambda n: resets(queue, n, floor))
    return name, int(left(queue, name)), resets(queue, name, floor), floor


def report(queue, config):
    """For the dashboard: each authorized provider with what is left in its fullest window."""
    rows = []
    for name in (n for n in PROVIDERS if provider_authorized(config, n)):
        window = max(known(queue, name), key=lambda w: w["used"], default=None)
        rows.append({"provider": name, "left": int(100-window["used"]) if window else None, "resets": window["resets"] if window else None})
    return rows
