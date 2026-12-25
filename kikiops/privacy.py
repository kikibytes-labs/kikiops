"""Conservative secret-pattern checks. Never return or log matching text."""
from __future__ import annotations
import re
import hashlib
import json

MAX_REVIEW_BYTES=32*1024*1024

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

def scanner_digest():
    rules=[(label,pattern.pattern.decode("ascii"),pattern.flags) for label,pattern in PATTERNS]
    return hashlib.sha256(json.dumps([1,rules],separators=(",",":")).encode()).hexdigest()

def match_locations(data, *, limit=1000):
    """Bounded coordinates only; never return matching bytes or their hashes."""
    rows=[]
    for label,pattern in PATTERNS:
        for match in pattern.finditer(data):
            if len(rows)>=limit:raise ValueError("Credential finding limit exceeded; source remains blocked")
            rows.append({"rule":label,"start":match.start(),"end":match.end()})
    rows.sort(key=lambda row:(row["start"],row["end"],row["rule"]))
    offset=0;line=1
    for row in rows:
        while offset<row["start"]:
            end=min(offset+1024*1024,row["start"])
            line+=data[offset:end].count(b"\n");offset=end
        row["line"]=line
    return rows

def require_snapshot_review(project,report):
    """Explicit private operator assertion, never automatic secret classification."""
    from .config import read_private
    from pathlib import Path
    rows=report["findings"]
    if any(row["rule"]=="credential-path" for row in rows):
        raise ValueError("Credential-shaped committed path; model snapshot blocked")
    if project.credential_review is None:
        if rows:raise ValueError("Potential credential pattern; model snapshot blocked (content not logged)")
        return
    path=project.credential_review
    source=Path(__file__).resolve().parent.parent
    if any(root==path.resolve() or root in path.resolve().parents for root in (source,project.path.resolve())):
        raise ValueError("Credential review must remain outside source")
    try:review=json.loads(read_private(path,MAX_REVIEW_BYTES))
    except (ValueError,OSError):raise ValueError("Invalid private credential review; model snapshot blocked") from None
    binding=("schema","project","repository","head","scanner_digest")
    carry=isinstance(review,dict) and review.pop("carry",None)
    if carry=="unchanged_files" and isinstance(review.get("findings"),list):
        # Explicit opt-in: a reviewed match stays reviewed only in the byte-identical
        # file at the same path. Anything new or edited still blocks.
        same=lambda row:tuple(row.get(k) for k in rows[0]) if rows and isinstance(row,dict) else None
        reviewed={same(row):row for row in review["findings"]}
        review={**review,"head":report["head"],"findings":[reviewed.get(same(row)) for row in rows]}
    elif carry not in (None,False):raise ValueError("Credential review does not match exact snapshot and scanner")
    if (not isinstance(review,dict) or set(review)!=set(binding)|{"findings"}
            or type(review.get("schema")) is not int
            or any(review.get(key)!=report[key] for key in binding)
            or not isinstance(review["findings"],list) or len(review["findings"])!=len(rows)):
        raise ValueError("Credential review does not match exact snapshot and scanner")
    for actual,approved in zip(rows,review["findings"]):
        if (not isinstance(approved,dict) or set(approved)!=set(actual)|{"classification","evidence"}
                or any(type(approved.get(k)) is not type(v) or approved.get(k)!=v for k,v in actual.items())
                or approved["classification"]!="non_secret"
                or not isinstance(approved["evidence"],str) or not 40<=len(approved["evidence"].strip())<=2000
                or len(approved["evidence"].encode())>2000
                or findings(approved["evidence"].encode())):
            raise ValueError("Every exact credential finding needs verified non-secret evidence")
