#!/usr/bin/env python3
"""
secret_scan.py — Fail if a tracked file contains something that looks like a credential.

A small stdlib-only check for the mistakes this repository has actually made:
API keys pasted into source, and real keys saved over the tools/agent_keys.json
placeholders. It is not a replacement for a full scanner such as gitleaks, and it
does not look at git history.

Usage:
    python3 tools/secret_scan.py             # every tracked file, as it is on disk
    python3 tools/secret_scan.py --staged    # what is about to be committed

If a match is a false alarm, add "secret-scan: allow" in a comment on that line.
Findings show the file and line, never the value.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEYS_FILE = "tools/agent_keys.json"
PLACEHOLDER_PREFIX = "replace-with-"
ALLOW = "secret-scan: allow"

KNOWN_FORMATS = re.compile(
    r"sk-ant-[\w-]{20,}"
    r"|\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{36,}"
    r"|\bgithub_pat_\w{40,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[\w-]{10,}"
    r"|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"
)
# API_KEY = "...", "apiKey": "...", SECRET=..., Bearer ...
ASSIGNED = re.compile(
    r"(?:(?:key|token|secret|password|passwd)[\"']?\s*[:=]\s*|bearer\s+)[\"']?([\w+/=-]{24,})",
    re.IGNORECASE,
)


def looks_random(value: str) -> bool:
    """Generated keys mix upper case, lower case and digits; names and placeholders don't."""
    return all(re.search(p, value) for p in ("[a-z]", "[A-Z]", "[0-9]"))


def scan_text(path: str, text: str) -> list[tuple[int, str]]:
    """Return (line number, reason) for each suspicious line."""
    if path == KEYS_FILE:
        try:
            values = json.loads(text).values()
        except (ValueError, AttributeError):
            return [(1, "is not a JSON object of placeholders")]
        if any(not str(v).startswith(PLACEHOLDER_PREFIX) for v in values):
            return [(1, "contains real agent keys; only placeholders may be committed")]
        return []

    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        if ALLOW in line:
            continue
        if KNOWN_FORMATS.search(line):
            findings.append((number, "matches a known credential format"))
        elif any(looks_random(m.group(1)) for m in ASSIGNED.finditer(line)):
            findings.append((number, "assigns a random-looking value to a key, token or password"))
    return findings


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def scan_repo(root: Path = ROOT, staged: bool = False) -> list[str]:
    if staged:
        listing = _git(root, "diff", "--cached", "--name-only", "--diff-filter=d", "-z")
    else:
        listing = _git(root, "ls-files", "-z")

    results = []
    for path in filter(None, listing.decode().split("\0")):
        try:
            data = _git(root, "show", f":{path}") if staged else (root / path).read_bytes()
        except (OSError, subprocess.CalledProcessError):
            continue  # deleted on disk, or a submodule
        if b"\0" in data[:8192]:
            continue  # binary
        for number, reason in scan_text(path, data.decode("utf-8", errors="replace")):
            results.append(f"{path}:{number}: {reason}")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Look for credentials in tracked files.")
    parser.add_argument("--staged", action="store_true", help="Scan staged content only")
    args = parser.parse_args()

    findings = scan_repo(staged=args.staged)
    if findings:
        print("Possible credentials found:", *findings, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    main()
