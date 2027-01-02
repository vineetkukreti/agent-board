"""
Agent Board — find ticket references in text that comes from GitHub.

A wrong match is costly: merging a pull request closes the tickets it was for.
So text that only looks like a ticket ("SHA-256", "GPT-5") must not match, and
a ticket that a description merely mentions must not be closed.
"""

from __future__ import annotations

import os
import re

# #123 (but not other/repo#123 or &#39;) and AB-123. The length limit keeps the
# number inside SQLite's 64-bit integer range.
_REF = r"(?:(?<![\w&])#(\d{1,18})|(?<![A-Za-z0-9])([A-Z][A-Z0-9]+)-(\d{1,18}))(?![A-Za-z0-9])"
_REF_PATTERN = re.compile(_REF)

# The keywords GitHub itself uses to close issues. Only the keyword ignores case.
_CLOSING_PATTERN = re.compile(
    r"(?<!\w)(?i:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+" + _REF
)

_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)

# GitHub puts the pull request's own number in commits it creates on merge.
_GENERATED_PR_NUMBER = re.compile(r"\A(Merge pull request )#\d+|\A([^\n]*)\(#\d+\)(?=\s*(?:\n|\Z))")

# Common names that have the shape of a ticket reference. Used only while
# GITHUB_TICKET_PREFIXES is not set. GH-12 and PR-12 mean GitHub's own numbers.
_NOT_TICKET_PREFIXES = frozenset(
    "AES AGPL APACHE BASE BSD CUDA CVE CWE ES GH GMT GPL GPT HS HTTP ICD IEEE "
    "ISO LGPL MD MPL PEP PR RFC RS RSA SHA SSL TLS USB UTC UTF WCAG".split()
)


def _is_ticket_prefix(prefix: str) -> bool:
    configured = {
        p.strip().upper()
        for p in os.getenv("GITHUB_TICKET_PREFIXES", "").split(",")
        if p.strip()
    }
    return prefix in configured if configured else prefix not in _NOT_TICKET_PREFIXES


def _ids(pattern: re.Pattern, text: str | None) -> set[int]:
    found: set[int] = set()
    for hash_number, prefix, number in pattern.findall(text or ""):
        if hash_number:
            found.add(int(hash_number))
        elif _is_ticket_prefix(prefix):
            found.add(int(number))
    return found


def ticket_ids(text: str | None) -> set[int]:
    """Ticket IDs in a title, branch name or commit message."""
    return _ids(_REF_PATTERN, text)


def commit_ticket_ids(commit: dict) -> set[int]:
    """Ticket IDs in a commit, without the PR number GitHub adds on merge."""
    message = commit.get("message") or ""
    if (commit.get("committer") or {}).get("username") == "web-flow":
        message = _GENERATED_PR_NUMBER.sub(
            lambda m: m.group(1) or m.group(2) or "", message
        )
    return ticket_ids(message)


def pull_request_ticket_ids(
    title: str | None, body: str | None, branch: str | None
) -> tuple[set[int], set[int]]:
    """Return (all referenced tickets, those to close when the PR merges).

    The title and the branch say what the PR is for. The description also names
    related work, so there a closing keyword is needed ("Closes #12").
    """
    visible_body = _HTML_COMMENT.sub("", body or "")
    closing = ticket_ids(title) | ticket_ids(branch) | _ids(_CLOSING_PATTERN, visible_body)
    return closing | ticket_ids(visible_body), closing
