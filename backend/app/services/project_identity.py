"""
Agent Board — Canonical project identity resolution and mix-up detection.

Projects are identified by their git repository root when the working directory
lies inside a git repository, or by the normalized full directory path when
there is no git repository. The folder name is used only as a human-readable
label (disambiguated with parent directory segments when two distinct roots
share the same folder name).
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite

# Common subdirectory names skipped when picking a disambiguating parent label
_GENERIC_SUBDIRS = frozenset({
    "server",
    "client",
    "src",
    "app",
    "backend",
    "frontend",
    "api",
    "web",
    "packages",
    "libs",
    "lib",
    "pkg",
    "cmd",
    "internal",
    "services",
})


def _is_windows_abs(path: str) -> bool:
    return len(path) >= 2 and path[1] == ":" and path[0].isalpha()


def normalize_path(cwd: str) -> str:
    """Normalize a working directory path without consulting the server's CWD."""
    raw = (cwd or "").strip()
    if not raw:
        return ""

    # Normalize Windows-style backslashes when a Windows path is passed on Linux.
    if _is_windows_abs(raw) or ("\\" in raw and "/" not in raw):
        normalized = raw.replace("\\", "/")
        drive, rest = (normalized[:2], normalized[2:]) if _is_windows_abs(normalized) else ("", normalized)
        norm_rest = posixpath.normpath(rest) if rest else "/"
        if norm_rest == ".":
            norm_rest = "/"
        return f"{drive}{norm_rest}"

    if raw.startswith("/"):
        # Resolve symlinks when the path exists locally so aliased paths unify.
        if os.path.exists(raw):
            resolved = os.path.realpath(raw)
            if os.path.isfile(resolved):
                resolved = os.path.dirname(resolved)
            return resolved
        return posixpath.normpath(raw)

    # Relative path: normalize cleanly without resolving against the backend server's CWD.
    return posixpath.normpath(raw)


def _has_git_marker(directory: Path) -> bool:
    """Return True if *directory* contains a .git directory or .git file."""
    git_entry = directory / ".git"
    try:
        return git_entry.is_dir() or git_entry.is_file()
    except OSError:
        return False


def resolve_project_root(cwd: str) -> tuple[str, str]:
    """Resolve *cwd* to ``(canonical_root_path, identity_source)``.

    ``identity_source`` is:
      - ``"git_root"`` when a ``.git`` directory or file is found at or above *cwd*
      - ``"cwd"`` when no git root exists (uses the normalized full path)
      - ``"none"`` when *cwd* is empty
    """
    norm = normalize_path(cwd)
    if not norm:
        return "", "none"

    # Only walk the local filesystem for POSIX absolute paths so relative paths
    # never accidentally match the Agent Board server's own git repository.
    if norm.startswith("/"):
        current = Path(norm)
        # Walk up ancestors, stopping before filesystem root "/".
        while current != current.parent:
            if _has_git_marker(current):
                try:
                    return os.path.realpath(str(current)), "git_root"
                except OSError:
                    return str(current), "git_root"
            current = current.parent

    return norm, "cwd"


def slugify(text: str) -> str:
    """Turn an arbitrary label into a URL-friendly slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "project"


def _path_segments(root_path: str) -> list[str]:
    """Return non-empty path segments for *root_path* (excluding drive letter)."""
    cleaned = root_path.replace("\\", "/")
    if _is_windows_abs(cleaned):
        cleaned = cleaned[2:]
    return [seg for seg in cleaned.split("/") if seg and seg != "."]


def label_from_root(root_path: str) -> tuple[str, str]:
    """Build the default human-readable ``(name, slug)`` label from a root path.

    Uses only the leaf folder name of the canonical root as the display label.
    """
    segments = _path_segments(root_path)
    if not segments:
        return "Root", "root"
    leaf = segments[-1]
    name = re.sub(r"[-_]+", " ", leaf).strip().title() or "Project"
    slug = slugify(leaf)
    return name, slug


def _candidate_labels(root_path: str) -> list[tuple[str, str]]:
    """Generate increasingly specific ``(name, slug)`` candidates for *root_path*."""
    base_name, base_slug = label_from_root(root_path)
    candidates: list[tuple[str, str]] = [(base_name, base_slug)]

    segments = _path_segments(root_path)
    parents = segments[:-1]

    if parents:
        # Walk upwards from the immediate parent. If the immediate parent is a
        # generic subdir name (e.g. "backend" in /w/bank/backend/app), start with
        # enough parent context to include the first non-generic ancestor.
        start_depth = 1
        while start_depth < len(parents) and parents[-start_depth].lower() in _GENERIC_SUBDIRS:
            start_depth += 1

        for depth in range(start_depth, len(parents) + 1):
            ctx_segments = parents[-depth:]
            ctx_label = "/".join(ctx_segments)
            cand_name = f"{base_name} ({ctx_label})"
            cand_slug = slugify("-".join([*ctx_segments, segments[-1]]))
            pair = (cand_name, cand_slug)
            if pair not in candidates:
                candidates.append(pair)

    short_hash = hashlib.sha256(root_path.encode("utf-8")).hexdigest()[:8]
    candidates.append((f"{base_name} ({short_hash})", f"{base_slug}-{short_hash}"))
    return candidates


async def choose_unique_label(
    db: aiosqlite.Connection,
    root_path: str,
    preferred_name: str | None = None,
    preferred_slug: str | None = None,
) -> tuple[str, str]:
    """Choose a ``(name, slug)`` pair that does not collide with existing projects."""
    cursor = await db.execute("SELECT name, slug FROM projects")
    rows = await cursor.fetchall()
    existing_names = {r["name"].lower() for r in rows if r["name"]}
    existing_slugs = {r["slug"].lower() for r in rows if r["slug"]}

    candidates: list[tuple[str, str]] = []
    if preferred_name or preferred_slug:
        base_name, base_slug = label_from_root(root_path)
        p_name = (preferred_name or base_name).strip()
        p_slug = slugify(preferred_slug or p_name or base_slug)
        candidates.append((p_name, p_slug))
    candidates.extend(_candidate_labels(root_path))

    for name, slug in candidates:
        if name.lower() not in existing_names and slug.lower() not in existing_slugs:
            return name, slug

    # Extremely unlikely fallback if every candidate collided
    base_name, base_slug = label_from_root(root_path)
    counter = 2
    while True:
        name = f"{base_name} ({counter})"
        slug = f"{base_slug}-{counter}"
        if name.lower() not in existing_names and slug.lower() not in existing_slugs:
            return name, slug
        counter += 1


def _parse_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _stored_root_from_project_row(row: aiosqlite.Row | dict[str, Any]) -> tuple[str, str]:
    """Return ``(canonical_root, identity_source)`` recorded on a project row."""
    root_path = row["root_path"] if "root_path" in row.keys() else None
    if root_path:
        return resolve_project_root(root_path)
    meta = _parse_metadata(row["metadata"] if "metadata" in row.keys() else None)
    meta_cwd = meta.get("root_path") or meta.get("cwd") or ""
    if meta_cwd:
        return resolve_project_root(str(meta_cwd))
    return "", "none"


def detect_tech_stack(cwd: str) -> list[str]:
    """Quick tech stack detection from indicator files in a directory."""
    tech: list[str] = []
    indicators = {
        "package.json": "JavaScript/Node.js",
        "tsconfig.json": "TypeScript",
        "pyproject.toml": "Python",
        "requirements.txt": "Python",
        "setup.py": "Python",
        "Cargo.toml": "Rust",
        "go.mod": "Go",
        "Gemfile": "Ruby",
        "pom.xml": "Java",
        "build.gradle": "Java/Gradle",
        "Dockerfile": "Docker",
        "docker-compose.yml": "Docker Compose",
        "docker-compose.yaml": "Docker Compose",
        "next.config.js": "Next.js",
        "next.config.ts": "Next.js",
        "next.config.mjs": "Next.js",
        "vite.config.js": "Vite",
        "vite.config.ts": "Vite",
        "angular.json": "Angular",
        "tailwind.config.js": "TailwindCSS",
        "tailwind.config.ts": "TailwindCSS",
    }
    try:
        for filename, tech_name in indicators.items():
            if os.path.exists(os.path.join(cwd, filename)):
                if tech_name not in tech:
                    tech.append(tech_name)
    except OSError:
        pass
    return tech


async def find_project_by_cwd(
    db: aiosqlite.Connection,
    cwd: str,
) -> dict[str, Any] | None:
    """Find an existing project matching *cwd*'s canonical root path.

    Checks ``projects.root_path`` first, then adopts a legacy project whose
    ``root_path`` is NULL and whose ``metadata.cwd`` resolves to the exact same
    canonical root path. Never matches solely by folder name or slug.
    """
    root_path, _source = resolve_project_root(cwd)
    if not root_path:
        return None

    cursor = await db.execute(
        "SELECT id, name, slug, root_path, description, status, metadata, created_at, updated_at "
        "FROM projects WHERE root_path = ? LIMIT 1",
        (root_path,),
    )
    row = await cursor.fetchone()
    if row is not None:
        return dict(row)

    # Legacy compatibility: match a project created before root_path existed
    # ONLY if its recorded metadata.cwd resolves to the exact same canonical root.
    cursor = await db.execute(
        "SELECT id, name, slug, root_path, description, status, metadata, created_at, updated_at "
        "FROM projects WHERE root_path IS NULL ORDER BY id ASC"
    )
    for candidate in await cursor.fetchall():
        meta = _parse_metadata(candidate["metadata"])
        meta_cwd = meta.get("root_path") or meta.get("cwd") or ""
        if not meta_cwd:
            continue
        candidate_root, _ = resolve_project_root(str(meta_cwd))
        if candidate_root == root_path:
            return dict(candidate)

    return None


async def find_or_create_project_for_cwd(
    db: aiosqlite.Connection,
    cwd: str,
    now: str,
) -> dict[str, Any] | None:
    """Find or create the project corresponding to *cwd*.

    Returns a dict with ``id``, ``name``, ``slug``, ``root_path``, and
    ``identity_source``, or ``None`` when *cwd* is empty.
    """
    root_path, identity_source = resolve_project_root(cwd)
    if not root_path:
        return None

    existing = await find_project_by_cwd(db, cwd)
    if existing is not None:
        # Backfill root_path on legacy projects once matched unambiguously.
        if not existing.get("root_path"):
            meta = _parse_metadata(existing.get("metadata"))
            meta.setdefault("cwd", cwd)
            meta["root_path"] = root_path
            meta["identity_source"] = identity_source
            try:
                await db.execute(
                    "UPDATE projects SET root_path = ?, metadata = ?, updated_at = ? WHERE id = ? AND root_path IS NULL",
                    (root_path, json.dumps(meta), now, existing["id"]),
                )
                existing["root_path"] = root_path
            except sqlite3.IntegrityError:
                pass
        existing["identity_source"] = identity_source
        return existing

    name, slug = await choose_unique_label(db, root_path)
    tech_stack = detect_tech_stack(root_path) or detect_tech_stack(cwd)
    project_metadata = json.dumps({
        "cwd": cwd,
        "root_path": root_path,
        "identity_source": identity_source,
        "tech_stack": tech_stack,
        "auto_registered": True,
    })
    description = f"Auto-detected from {root_path}"
    if tech_stack:
        description += f"\nTech stack: {', '.join(tech_stack)}"

    try:
        cursor = await db.execute(
            """INSERT INTO projects (name, slug, root_path, description, metadata, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (name, slug, root_path, description, project_metadata, now, now),
        )
        return {
            "id": cursor.lastrowid,
            "name": name,
            "slug": slug,
            "root_path": root_path,
            "identity_source": identity_source,
        }
    except sqlite3.IntegrityError:
        # Handle concurrent auto-register racing for the same root_path
        cursor = await db.execute(
            "SELECT id, name, slug, root_path FROM projects WHERE root_path = ? LIMIT 1",
            (root_path,),
        )
        row = await cursor.fetchone()
        if row is not None:
            result = dict(row)
            result["identity_source"] = identity_source
            return result
        raise


def _is_subpath(child: str, parent: str) -> bool:
    """Return True if *child* is strictly inside *parent*."""
    if not child or not parent or child == parent:
        return False
    p = parent.rstrip("/")
    if not p:
        return child.startswith("/") and child != "/"
    return child.startswith(p + "/")


async def detect_project_mixups(db: aiosqlite.Connection) -> list[dict[str, Any]]:
    """Inspect projects and their sessions to list likely mixed projects.

    A project is flagged when its sessions (and/or its stored ``root_path`` /
    legacy ``metadata.cwd``) span two or more distinct canonical roots.
    Non-git parent/child paths (e.g. ``/w/app`` and ``/w/app/src``) are merged
    under the parent root so working from subdirectories of a non-git project
    does not trigger false positives; distinct ``.git`` roots are never merged.
    """
    cursor = await db.execute(
        "SELECT id, name, slug, root_path, metadata, status FROM projects ORDER BY id ASC"
    )
    projects = await cursor.fetchall()

    mixups: list[dict[str, Any]] = []

    for proj in projects:
        pid = proj["id"]
        stored_root, stored_source = _stored_root_from_project_row(proj)

        s_cursor = await db.execute(
            """SELECT id, session_id, ticket_id, cwd, total_cost_usd, started_at
               FROM agent_sessions
               WHERE project_id = ?
               ORDER BY started_at ASC""",
            (pid,),
        )
        sessions = await s_cursor.fetchall()

        # Group sessions by resolved canonical root
        groups: dict[str, dict[str, Any]] = {}
        unknown_cwd_sessions = 0

        for s in sessions:
            raw_cwd = (s["cwd"] or "").strip()
            if not raw_cwd:
                unknown_cwd_sessions += 1
                continue
            r_path, r_source = resolve_project_root(raw_cwd)
            if not r_path:
                unknown_cwd_sessions += 1
                continue

            grp = groups.get(r_path)
            if grp is None:
                grp = {
                    "root_path": r_path,
                    "identity_source": r_source,
                    "session_ids": [],
                    "ticket_ids": set(),
                    "total_cost_usd": 0.0,
                    "sample_cwds": [],
                    "first_seen_at": s["started_at"],
                    "last_seen_at": s["started_at"],
                }
                groups[r_path] = grp

            grp["session_ids"].append(s["session_id"])
            if s["ticket_id"] is not None:
                grp["ticket_ids"].add(s["ticket_id"])
            grp["total_cost_usd"] += float(s["total_cost_usd"] or 0.0)
            if raw_cwd not in grp["sample_cwds"] and len(grp["sample_cwds"]) < 5:
                grp["sample_cwds"].append(raw_cwd)
            if s["started_at"] and (not grp["last_seen_at"] or s["started_at"] > grp["last_seen_at"]):
                grp["last_seen_at"] = s["started_at"]

        # Include the project's stored root even if it currently has 0 sessions,
        # so a mismatch between stored root and recorded sessions is surfaced.
        if stored_root and stored_root not in groups and groups:
            groups[stored_root] = {
                "root_path": stored_root,
                "identity_source": stored_source,
                "session_ids": [],
                "ticket_ids": set(),
                "total_cost_usd": 0.0,
                "sample_cwds": [stored_root],
                "first_seen_at": None,
                "last_seen_at": None,
            }

        # Collapse non-git child paths into a non-git ancestor in the same project
        # (e.g. /w/demo and /w/demo/sub when neither is a git repo).
        sorted_roots = sorted(groups.keys(), key=len)
        collapsed_into: dict[str, str] = {}
        for child_root in sorted_roots:
            child_grp = groups[child_root]
            if child_grp["identity_source"] == "git_root":
                continue
            for parent_root in sorted_roots:
                if parent_root == child_root or parent_root in collapsed_into:
                    continue
                if _is_subpath(child_root, parent_root):
                    collapsed_into[child_root] = parent_root
                    break

        for child_root, parent_root in collapsed_into.items():
            child_grp = groups.pop(child_root)
            parent_grp = groups[parent_root]
            parent_grp["session_ids"].extend(child_grp["session_ids"])
            parent_grp["ticket_ids"].update(child_grp["ticket_ids"])
            parent_grp["total_cost_usd"] += child_grp["total_cost_usd"]
            for scwd in child_grp["sample_cwds"]:
                if scwd not in parent_grp["sample_cwds"] and len(parent_grp["sample_cwds"]) < 5:
                    parent_grp["sample_cwds"].append(scwd)
            if child_grp["first_seen_at"] and (
                not parent_grp["first_seen_at"] or child_grp["first_seen_at"] < parent_grp["first_seen_at"]
            ):
                parent_grp["first_seen_at"] = child_grp["first_seen_at"]
            if child_grp["last_seen_at"] and (
                not parent_grp["last_seen_at"] or child_grp["last_seen_at"] > parent_grp["last_seen_at"]
            ):
                parent_grp["last_seen_at"] = child_grp["last_seen_at"]

        if len(groups) < 2:
            continue

        roots_out = []
        for r_path in sorted(groups.keys()):
            grp = groups[r_path]
            cand_name, cand_slug = _candidate_labels(r_path)[0]
            if r_path != stored_root and len(_candidate_labels(r_path)) > 1:
                # Suggest a disambiguated label for non-primary roots
                cand_name, cand_slug = _candidate_labels(r_path)[1]
            roots_out.append({
                "root_path": r_path,
                "identity_source": grp["identity_source"],
                "suggested_name": cand_name,
                "suggested_slug": cand_slug,
                "session_count": len(grp["session_ids"]),
                "ticket_count": len(grp["ticket_ids"]),
                "total_cost_usd": round(grp["total_cost_usd"], 6),
                "sample_cwds": grp["sample_cwds"],
                "is_stored_root": bool(stored_root and r_path == stored_root),
                "first_seen_at": grp["first_seen_at"],
                "last_seen_at": grp["last_seen_at"],
            })

        mixups.append({
            "project_id": pid,
            "project_name": proj["name"],
            "project_slug": proj["slug"],
            "stored_root_path": stored_root or None,
            "root_count": len(roots_out),
            "unknown_cwd_sessions": unknown_cwd_sessions,
            "roots": roots_out,
        })

    return mixups
