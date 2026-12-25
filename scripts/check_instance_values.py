#!/usr/bin/env python3
"""Instance-values guard: no tracked file may hold a value of a running instance.

The code repository is public, so it describes mechanisms and never the production instance (docs repository,
04-designs/instance-separation.md, step 3). Tests and examples use placeholders (``example-project``,
``123456789012``, ``example.org``); the instance's own values come from the environment, Terraform variables or
organisation secrets. This check fails when a tracked file has:

- ``service-account``: a service-account address ``name@<project>.iam.gserviceaccount.com`` with a literal
  project that is not a placeholder (``${...}``, ``$PROJECT`` and Google's ``gcp-sa-*`` agents are fine);
- ``project-number``: ``projects/<10 or more digits>`` other than a placeholder number;
- ``run-app``: a ``*.run.app`` address (a service's own address) other than an ``example`` one;
- ``bucket``: ``gs://<name>`` with a literal name that doesn't start with a placeholder prefix;
- ``denylisted``: a value whose SHA-256 is in scripts/instance_denylist.sha256. The list holds hashes only, so it
  reveals nothing readable; a maintainer adds a value's hash with ``--hash VALUE``. (A short number's hash can be
  brute-forced, so the list is a guard against slips, not a way to keep a value secret.)

Findings name the file, the line and the rule, never the value. Run by scripts/tests (so CI runs it on every pull
request) or by hand:

    python3 scripts/check_instance_values.py [--root DIR]
    python3 scripts/check_instance_values.py --hash VALUE   # the line to add to the denylist

Exit codes: 0 clean, 1 findings.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DENYLIST = "scripts/instance_denylist.sha256"
MAX_BYTES = 8 * 1024 * 1024
SKIP_DIRS = {".git", ".pytest_cache", ".ruff_cache", "node_modules", ".venv", "venv", "__pycache__", ".terraform"}

# Files another pull request is changing at the time this guard landed: they are checked again (and taken off
# this list) by the follow-up that scrubs them. Every entry says why it is here.
PENDING = {
    "services/site/tests/test_system.py": "changed by system#226/#227; its project placeholder follows",
    "config/approvals.yaml": "its App IDs and owner login move to the environment in a separate, owner-approved PR",
    "config/dedi.yaml": "its domain and project move to the environment in a separate, owner-approved PR",
    "config/site.yaml": "its domain moves to a Terraform variable in a separate, owner-approved PR",
    "ledger/install.sh": "its project moves to the environment in a separate, owner-approved PR",
    "bootstrap/bootstrap.sh": "usage example, in a separate, owner-approved PR (bootstrap/** is sensitive)",
    "bootstrap/build-gateway.sh": "usage example, in a separate, owner-approved PR (bootstrap/** is sensitive)",
    "bootstrap/github-apps.sh": "usage example, in a separate, owner-approved PR (bootstrap/** is sensitive)",
    "infra/terraform/database.tf": "a comment, in a separate, owner-approved PR (infra/** is sensitive)",
}

PLACEHOLDER_PROJECTS = {"example-project", "my-project", "test-project", "project", "your-project"}
PLACEHOLDER_BUCKET_PREFIXES = ("example", "test", "my-", "your-", "lc-", "bucket", "b/", "x/")

SERVICE_ACCOUNT = re.compile(r"[A-Za-z0-9._-]+@([a-z][a-z0-9-]{4,28}[a-z0-9])\.iam\.gserviceaccount\.com")
PROJECT_NUMBER = re.compile(r"projects/(\d{10,})")
RUN_APP = re.compile(r"\b((?:[a-z0-9-]+\.)+run\.app)\b", re.IGNORECASE)
BUCKET = re.compile(r"gs://([a-z0-9][a-z0-9._-]*)")
TOKEN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
SEGMENT = re.compile(r"[._-]")
MAX_SEGMENTS = 6   # the longest value we look for, in parts split at . - _
MIN_LENGTH = 5     # the shortest


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str

    def __str__(self):
        return f"{self.path}:{self.line}: {self.rule}"


def sha256(value: str) -> str:
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()


def load_denylist(root: Path) -> set:
    """The hashes in the denylist: one 64-character hex digest per line; # starts a comment."""
    path = root / DENYLIST
    if not path.exists():
        return set()
    hashes = set()
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", line):
            raise ValueError(f"{DENYLIST}:{number}: not a SHA-256 hex digest")
        hashes.add(line)
    return hashes


def _placeholder_number(digits: str) -> bool:
    return set(digits) == {"0"} or "12345678901234567890".startswith(digits) or len(set(digits)) == 1


def _candidates(line: str):
    """Every run of up to MAX_SEGMENTS parts of each token (lower case), as the denylist hashes them."""
    for token in TOKEN.findall(line.lower()):
        if len(token) < MIN_LENGTH:
            continue
        cuts = [0] + [m.end() for m in SEGMENT.finditer(token)]
        ends = [m.start() for m in SEGMENT.finditer(token)] + [len(token)]
        for i, start in enumerate(cuts):
            for j in range(i, min(i + MAX_SEGMENTS, len(ends))):
                value = token[start:ends[j]]
                if len(value) >= MIN_LENGTH:
                    yield value


def scan_text(path: str, text: str, denied: set) -> list:
    """The findings in one file's text."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        rules = set()
        for m in SERVICE_ACCOUNT.finditer(line):
            project = m.group(1)
            if project not in PLACEHOLDER_PROJECTS and not project.startswith("gcp-sa-"):
                rules.add("service-account")
        for m in PROJECT_NUMBER.finditer(line):
            if not _placeholder_number(m.group(1)):
                rules.add("project-number")
        for m in RUN_APP.finditer(line):
            if not m.group(1).lower().startswith("example"):
                rules.add("run-app")
        for m in BUCKET.finditer(line):
            if not m.group(1).startswith(PLACEHOLDER_BUCKET_PREFIXES):
                rules.add("bucket")
        if denied and any(sha256(value) in denied for value in _candidates(line)):
            rules.add("denylisted")
        found.extend(Finding(path, number, rule) for rule in sorted(rules))
    return found


def tracked_files(root: Path) -> list:
    """The repository's tracked files (git ls-files), or every file when it isn't a git checkout."""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True).stdout
        return sorted(p for p in out.decode("utf-8").split("\0") if p)
    except (OSError, subprocess.CalledProcessError):
        files = []
        for directory, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            files += [str((Path(directory) / n).relative_to(root)) for n in names]
        return sorted(files)


def scan(root: Path = ROOT, pending: dict = None) -> list:
    """Every finding in the repository's tracked files, except in the pending files and the denylist itself."""
    root = Path(root)
    pending = PENDING if pending is None else pending
    denied = load_denylist(root)
    found = []
    for rel in tracked_files(root):
        if rel in pending or rel == DENYLIST:
            continue
        path = root / rel
        try:
            if not path.is_file() or path.stat().st_size > MAX_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue  # binary
        found += scan_text(rel, data.decode("utf-8", errors="replace"), denied)
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--hash", metavar="VALUE", help="print the denylist line for a value and exit")
    args = ap.parse_args(argv)
    if args.hash is not None:
        print(sha256(args.hash))
        return 0
    found = scan(Path(args.root))
    for finding in found:
        print(finding)
    stale = [p for p in PENDING if (Path(args.root) / p).exists()
             and not scan_text(p, (Path(args.root) / p).read_text(encoding="utf-8", errors="replace"),
                               load_denylist(Path(args.root)))]
    for p in stale:
        print(f"note: {p} is clean now; take it off PENDING")
    print(f"{len(found)} instance values found" if found else "no instance values found")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
