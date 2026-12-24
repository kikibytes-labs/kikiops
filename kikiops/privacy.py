"""Conservative secret-pattern checks. Never return or log matching text."""
from __future__ import annotations
import re

# Patterns are intentionally limited to high-confidence formats; not a DLP guarantee.
PATTERNS = (
    ("private-key", re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("github-token", re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("api-token", re.compile(rb"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}")),
    ("aws-key-id", re.compile(rb"(?:AKIA|ASIA)[A-Z0-9]{16}")),
    ("bearer-jwt", re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("secret-assignment", re.compile(rb"(?i)\b(?:api[_-]?key|client[_-]?secret|access[_-]?token|password)\s*[:=]\s*['\"][A-Za-z0-9+/=_-]{24,}['\"]")),
)

def findings(data: bytes) -> list[str]:
    return [label for label,pattern in PATTERNS if pattern.search(data)]

def require_clear(data: bytes):
    if findings(data):
        raise ValueError("Potential credential pattern found; publication blocked (content not logged)")
