"""Tests for canonical project identification, migration, mix-up detection, and project splitting."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
from app.services.project_identity import label_from_root, resolve_project_root


# ─── Unit tests: canonical root resolution ─────────────────────────────────────


def test_non_git_paths_use_normalized_full_path():
    r1, s1 = resolve_project_root("/w/client-one/website")
    r2, s2 = resolve_project_root("/w/client-two/website")
    assert (r1, s1) == ("/w/client-one/website", "cwd")
    assert (r2, s2) == ("/w/client-two/website", "cwd")
    assert r1 != r2


def test_nested_generic_subdirs_without_git_do_not_collapse():
    r1, s1 = resolve_project_root("/w/shop/backend/app")
    r2, s2 = resolve_project_root("/w/bank/backend/app")
    assert (r1, s1) == ("/w/shop/backend/app", "cwd")
    assert (r2, s2) == ("/w/bank/backend/app", "cwd")
    assert r1 != r2


def test_path_normalization_handles_trailing_slash_and_dot_segments():
    r1, _ = resolve_project_root("/w/client-one/website/")
    r2, _ = resolve_project_root("/w/client-one/./website")
    r3, _ = resolve_project_root("/w/client-one/other/../website")
    assert r1 == r2 == r3 == "/w/client-one/website"


def test_git_root_unifies_deep_subdirectories(tmp_path: Path):
    shop_repo = tmp_path / "shop"
    (shop_repo / ".git").mkdir(parents=True)
    backend_app = shop_repo / "backend" / "app"
    frontend_src = shop_repo / "frontend" / "src" / "pages"
    backend_app.mkdir(parents=True)
    frontend_src.mkdir(parents=True)

    r_root, src_root = resolve_project_root(str(shop_repo))
    r_back, src_back = resolve_project_root(str(backend_app))
    r_front, src_front = resolve_project_root(str(frontend_src))

    expected = os.path.realpath(str(shop_repo))
    assert (r_root, src_root) == (expected, "git_root")
    assert (r_back, src_back) == (expected, "git_root")
    assert (r_front, src_front) == (expected, "git_root")


def test_git_worktree_or_submodule_file_marker_is_recognized(tmp_path: Path):
    wt = tmp_path / "client-one" / "website"
    sub = wt / "services" / "api"
    sub.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /somewhere/else/.git/worktrees/website\n")

    root, source = resolve_project_root(str(sub))
    assert root == os.path.realpath(str(wt))
    assert source == "git_root"


def test_symlink_resolves_to_same_canonical_root(tmp_path: Path):
    real_repo = tmp_path / "real-shop"
    (real_repo / ".git").mkdir(parents=True)
    sub = real_repo / "backend"
    sub.mkdir()
    link = tmp_path / "link-shop"
    link.symlink_to(real_repo)

    r_real, _ = resolve_project_root(str(sub))
    r_link, _ = resolve_project_root(str(link / "backend"))
    assert r_real == r_link == os.path.realpath(str(real_repo))


def test_relative_and_edge_paths_do_not_attach_to_server_repo():
    rel_root, rel_source = resolve_project_root("client-one/website")
    assert rel_root == "client-one/website"
    assert rel_source == "cwd"

    assert resolve_project_root("") == ("", "none")
    assert resolve_project_root("   ") == ("", "none")
    assert resolve_project_root("/") == ("/", "cwd")
    assert label_from_root("/") == ("Root", "root")


# ─── Integration tests: auto-register separation ──────────────────────────────


def test_auto_register_keeps_same_folder_name_projects_separate(
    client: TestClient,
    agent_headers: dict[str, str],
):
    resp1 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={
            "agent_name": "dev-a",
            "task_title": "Client one homepage",
            "task_description": "Update client one hero",
            "cwd": "/w/client-one/website",
            "session_id": "sess-c1",
        },
    )
    assert resp1.status_code == 201, resp1.text
    d1 = resp1.json()

    resp2 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={
            "agent_name": "dev-b",
            "task_title": "Client two homepage",
            "task_description": "Update client two hero",
            "cwd": "/w/client-two/website",
            "session_id": "sess-c2",
        },
    )
    assert resp2.status_code == 201, resp2.text
    d2 = resp2.json()

    # Different projects, tickets, and canonical roots
    assert d1["project_id"] != d2["project_id"]
    assert d1["project_root_path"] == "/w/client-one/website"
    assert d2["project_root_path"] == "/w/client-two/website"

    p1 = client.get(f"/api/v1/projects/{d1['project_id']}").json()
    p2 = client.get(f"/api/v1/projects/{d2['project_id']}").json()
    assert p1["name"] == "Website"
    assert p2["name"] == "Website (client-two)"
    assert p1["root_path"] == "/w/client-one/website"
    assert p2["root_path"] == "/w/client-two/website"
    assert p1["ticket_count"] == 1
    assert p2["ticket_count"] == 1

    # Re-registering with trailing slash reuses project 1
    resp3 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={
            "agent_name": "dev-a",
            "task_title": "Client one footer",
            "cwd": "/w/client-one/website/",
            "session_id": "sess-c1-2",
        },
    )
    assert resp3.status_code == 201
    assert resp3.json()["project_id"] == d1["project_id"]

    # Costs stay separated per project
    client.post(
        "/api/v1/tracking/sessions/sess-c1/end",
        headers=agent_headers,
        json={"input_tokens": 100_000, "output_tokens": 20_000, "summary": "c1 done"},
    )
    client.post(
        "/api/v1/tracking/sessions/sess-c2/end",
        headers=agent_headers,
        json={"input_tokens": 50_000, "output_tokens": 10_000, "summary": "c2 done"},
    )
    overview = client.get("/api/v1/tracking/overview", headers=agent_headers).json()
    by_proj = {row["name"]: row["cost"] for row in overview["top_projects"]}
    assert "Website" in by_proj
    assert "Website (client-two)" in by_proj
    assert by_proj["Website"] > by_proj["Website (client-two)"] > 0


def test_auto_register_nested_generic_subdirs_non_git_and_git(
    client: TestClient,
    agent_headers: dict[str, str],
    tmp_path: Path,
):
    # Case 1: non-git /w/shop/backend/app vs /w/bank/backend/app
    r1 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a1", "task_title": "Shop API", "cwd": "/w/shop/backend/app", "session_id": "s-ng-1"},
    ).json()
    r2 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a2", "task_title": "Bank API", "cwd": "/w/bank/backend/app", "session_id": "s-ng-2"},
    ).json()
    assert r1["project_id"] != r2["project_id"]
    p2 = client.get(f"/api/v1/projects/{r2['project_id']}").json()
    assert "bank/backend" in p2["name"]

    # Case 2: real git repos on disk — shop and bank each have .git
    shop = tmp_path / "shop"
    bank = tmp_path / "bank"
    (shop / ".git").mkdir(parents=True)
    (bank / ".git").mkdir(parents=True)
    (shop / "backend" / "app").mkdir(parents=True)
    (shop / "frontend" / "src").mkdir(parents=True)
    (bank / "backend" / "app").mkdir(parents=True)

    g1 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a1", "task_title": "Shop backend", "cwd": str(shop / "backend" / "app"), "session_id": "s-g-1"},
    ).json()
    g2 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a1", "task_title": "Shop frontend", "cwd": str(shop / "frontend" / "src"), "session_id": "s-g-2"},
    ).json()
    g3 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a2", "task_title": "Bank backend", "cwd": str(bank / "backend" / "app"), "session_id": "s-g-3"},
    ).json()

    # Shop backend + shop frontend unify into the same "Shop" project
    assert g1["project_id"] == g2["project_id"]
    assert g1["project_root_path"] == os.path.realpath(str(shop))
    # Bank backend is a separate "Bank" project
    assert g3["project_id"] != g1["project_id"]
    assert g3["project_root_path"] == os.path.realpath(str(bank))

    p_shop = client.get(f"/api/v1/projects/{g1['project_id']}").json()
    p_bank = client.get(f"/api/v1/projects/{g3['project_id']}").json()
    assert p_shop["name"] == "Shop"
    assert p_bank["name"] == "Bank"
    assert p_shop["ticket_count"] == 2
    assert p_bank["ticket_count"] == 1


def test_manual_project_without_root_is_not_hijacked_but_bound_project_is_matched(
    client: TestClient,
    admin_headers: dict[str, str],
    agent_headers: dict[str, str],
):
    # Create an unbound manual project named "Portal"
    unbound = client.post(
        "/api/v1/projects/",
        headers=admin_headers,
        json={"name": "Portal", "slug": "portal"},
    )
    assert unbound.status_code == 201
    unbound_id = unbound.json()["id"]

    # Auto-register in /w/acme/portal should NOT hijack the unbound manual project
    reg1 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a1", "task_title": "Portal work", "cwd": "/w/acme/portal", "session_id": "s-p1"},
    ).json()
    assert reg1["project_id"] != unbound_id

    # Explicitly bind a manual project to /w/beta/portal via root_path
    bound = client.post(
        "/api/v1/projects/",
        headers=admin_headers,
        json={"name": "Beta Portal", "slug": "beta-portal", "root_path": "/w/beta/portal"},
    )
    assert bound.status_code == 201
    bound_id = bound.json()["id"]

    # Duplicate root_path is rejected with 409
    dup = client.post(
        "/api/v1/projects/",
        headers=admin_headers,
        json={"name": "Beta Portal 2", "slug": "beta-portal-2", "root_path": "/w/beta/portal/"},
    )
    assert dup.status_code == 409

    # Auto-register in /w/beta/portal matches the bound project
    reg2 = client.post(
        "/api/v1/tracking/auto-register",
        headers=agent_headers,
        json={"agent_name": "a1", "task_title": "Beta work", "cwd": "/w/beta/portal", "session_id": "s-p2"},
    ).json()
    assert reg2["project_id"] == bound_id

    # Filter projects by ?cwd=
    found = client.get("/api/v1/projects/", params={"cwd": "/w/beta/portal/"}).json()
    assert len(found["data"]) == 1
    assert found["data"][0]["id"] == bound_id

    missing = client.get("/api/v1/projects/", params={"cwd": "/w/gamma/portal"}).json()
    assert missing["data"] == []


# ─── Legacy database migration, mix-up detection, and split ───────────────────


def test_legacy_db_migration_is_idempotent_and_adopts_first_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Simulate upgrading an existing DB created before projects.root_path existed."""
    db_file = tmp_path / "legacy.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setattr(database, "DB_PATH", str(db_file))

    # Build a legacy projects table WITHOUT root_path column
    conn = sqlite3.connect(str(db_file))
    conn.executescript("""
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            slug TEXT NOT NULL UNIQUE,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            metadata TEXT DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO projects (name, slug, description, metadata)
        VALUES ('Website', 'website', 'Auto-detected from /w/client-one/website',
                '{"cwd": "/w/client-one/website", "auto_registered": true}');
    """)
    conn.commit()
    conn.close()

    # Running init_db twice must migrate cleanly and idempotently
    asyncio.run(database.init_db())
    asyncio.run(database.init_db())

    conn = sqlite3.connect(str(db_file))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(projects)").fetchall()}
    assert "root_path" in cols
    conn.close()

    # Create an agent key for API calls
    from app.main import app
    from app.middleware.auth import generate_api_key, hash_api_key

    raw_key = generate_api_key()
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "INSERT INTO agents (name, display_name, status, api_key_hash) VALUES ('hook', 'Hook', 'active', ?)",
        (hash_api_key(raw_key),),
    )
    conn.commit()
    conn.close()
    headers = {"Authorization": f"Bearer {raw_key}"}

    with TestClient(app) as client:
        # /w/client-one/website adopts the legacy Website project and backfills root_path
        r1 = client.post(
            "/api/v1/tracking/auto-register",
            headers=headers,
            json={"agent_name": "dev", "task_title": "Task 1", "cwd": "/w/client-one/website", "session_id": "leg-1"},
        ).json()
        assert r1["project_id"] == 1
        p1 = client.get("/api/v1/projects/1").json()
        assert p1["root_path"] == "/w/client-one/website"

        # /w/client-two/website does NOT mix into legacy project 1
        r2 = client.post(
            "/api/v1/tracking/auto-register",
            headers=headers,
            json={"agent_name": "dev", "task_title": "Task 2", "cwd": "/w/client-two/website", "session_id": "leg-2"},
        ).json()
        assert r2["project_id"] != 1
        assert r2["project_root_path"] == "/w/client-two/website"


def test_mixups_detection_and_split_workflow(
    client: TestClient,
    temp_db: Path,
    admin_headers: dict[str, str],
    viewer_headers: dict[str, str],
    agent_headers: dict[str, str],
):
    # Unauthenticated mixups request is rejected
    assert client.get("/api/v1/projects/mixups").status_code == 401

    # Seed a legacy mixed project containing sessions & tickets from two unrelated roots
    conn = sqlite3.connect(str(temp_db))
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(
            "INSERT INTO projects (name, slug, description, metadata) VALUES (?, ?, ?, ?)",
            (
                "Website",
                "website",
                "Auto-detected from /w/client-one/website",
                json.dumps({"cwd": "/w/client-one/website", "auto_registered": True}),
            ),
        )
        mixed_pid = cur.lastrowid

        cur = conn.execute(
            "INSERT INTO sprints (name, project_id, status) VALUES ('Mixed Sprint', ?, 'active')",
            (mixed_pid,),
        )
        sprint_id = cur.lastrowid

        # Tickets: t1 (client-one), t2 (client-two), t3 (shared between both roots)
        t1 = conn.execute(
            "INSERT INTO tickets (title, project_id, sprint_id, status) VALUES ('C1 task', ?, ?, 'done')",
            (mixed_pid, sprint_id),
        ).lastrowid
        t2 = conn.execute(
            "INSERT INTO tickets (title, project_id, sprint_id, status) VALUES ('C2 task', ?, ?, 'in_progress')",
            (mixed_pid, sprint_id),
        ).lastrowid
        t3 = conn.execute(
            "INSERT INTO tickets (title, project_id, sprint_id, status) VALUES ('Shared task', ?, ?, 'in_progress')",
            (mixed_pid, sprint_id),
        ).lastrowid

        # Sessions spanning both roots
        conn.execute(
            """INSERT INTO agent_sessions (session_id, ticket_id, project_id, cwd, total_cost_usd, status)
               VALUES ('m-c1-1', ?, ?, '/w/client-one/website', 0.40, 'completed'),
                      ('m-c1-shared', ?, ?, '/w/client-one/website', 0.10, 'completed'),
                      ('m-c2-1', ?, ?, '/w/client-two/website', 0.25, 'completed'),
                      ('m-c2-sub', ?, ?, '/w/client-two/website/sub', 0.05, 'active'),
                      ('m-c2-shared', ?, ?, '/w/client-two/website', 0.15, 'completed')""",
            (t1, mixed_pid, t3, mixed_pid, t2, mixed_pid, t2, mixed_pid, t3, mixed_pid),
        )
        conn.commit()
    finally:
        conn.close()

    # 1. GET /api/v1/projects/mixups flags the mixed project accurately
    res = client.get("/api/v1/projects/mixups", headers=agent_headers)
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["count"] == 1
    entry = payload["data"][0]
    assert entry["project_id"] == mixed_pid
    assert entry["stored_root_path"] == "/w/client-one/website"
    assert entry["root_count"] == 2

    roots_by_path = {r["root_path"]: r for r in entry["roots"]}
    assert "/w/client-one/website" in roots_by_path
    assert "/w/client-two/website" in roots_by_path
    assert roots_by_path["/w/client-one/website"]["is_stored_root"] is True
    assert roots_by_path["/w/client-one/website"]["session_count"] == 2
    assert roots_by_path["/w/client-one/website"]["total_cost_usd"] == pytest.approx(0.50)

    # /w/client-two/website/sub collapsed cleanly under /w/client-two/website (non-git parent/child)
    assert roots_by_path["/w/client-two/website"]["is_stored_root"] is False
    assert roots_by_path["/w/client-two/website"]["session_count"] == 3
    assert roots_by_path["/w/client-two/website"]["total_cost_usd"] == pytest.approx(0.45)

    # 2. Viewer is forbidden from splitting a project
    forbid = client.post(
        f"/api/v1/projects/{mixed_pid}/split",
        headers=viewer_headers,
        json={"root_path": "/w/client-two/website"},
    )
    assert forbid.status_code == 403

    # 3. Admin splits /w/client-two/website out into a new project
    split_res = client.post(
        f"/api/v1/projects/{mixed_pid}/split",
        headers=admin_headers,
        json={"root_path": "/w/client-two/website", "name": "Client Two Website"},
    )
    assert split_res.status_code == 200, split_res.text
    sd = split_res.json()
    assert sd["created_target_project"] is True
    assert sd["target_project"]["name"] == "Client Two Website"
    assert sd["target_project"]["root_path"] == "/w/client-two/website"
    assert sd["sessions_moved"] == 3  # includes collapsed /sub session
    assert sd["tickets_moved"] == 1   # only t2; t3 is shared so left untouched
    assert sd["shared_ticket_ids"] == [t3]

    # Verify moved ticket's sprint_id was cleared (not dangling on old project's sprint)
    conn = sqlite3.connect(str(temp_db))
    conn.row_factory = sqlite3.Row
    t2_row = conn.execute("SELECT project_id, sprint_id FROM tickets WHERE id = ?", (t2,)).fetchone()
    t3_row = conn.execute("SELECT project_id, sprint_id FROM tickets WHERE id = ?", (t3,)).fetchone()
    conn.close()
    assert t2_row["project_id"] == sd["target_project"]["id"]
    assert t2_row["sprint_id"] is None
    assert t3_row["project_id"] == mixed_pid

    # 4. Mix-ups list is now clear!
    after = client.get("/api/v1/projects/mixups", headers=admin_headers).json()
    assert after["count"] == 0
    assert after["data"] == []


def test_splitting_primary_stored_root_clears_source_root_and_mixup(
    client: TestClient,
    temp_db: Path,
    admin_headers: dict[str, str],
):
    """Splitting out the root that was stored as source.root_path must not collide or leave a stale mix-up."""
    conn = sqlite3.connect(str(temp_db))
    try:
        pid = conn.execute(
            "INSERT INTO projects (name, slug, root_path, metadata) VALUES (?, ?, ?, ?)",
            ("Web", "web", "/w/one/web", json.dumps({"cwd": "/w/one/web"})),
        ).lastrowid
        conn.execute(
            """INSERT INTO agent_sessions (session_id, project_id, cwd, status)
               VALUES ('p-1', ?, '/w/one/web', 'completed'),
                      ('p-2', ?, '/w/two/web', 'completed')""",
            (pid, pid),
        )
        conn.commit()
    finally:
        conn.close()

    assert client.get("/api/v1/projects/mixups", headers=admin_headers).json()["count"] == 1

    res = client.post(
        f"/api/v1/projects/{pid}/split",
        headers=admin_headers,
        json={"root_path": "/w/one/web", "name": "One Web"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["target_project"]["root_path"] == "/w/one/web"

    # Source project had its stored root cleared, and mixups list is now empty
    src = client.get(f"/api/v1/projects/{pid}").json()
    assert src["root_path"] is None
    assert client.get("/api/v1/projects/mixups", headers=admin_headers).json()["count"] == 0


def test_clean_git_repo_and_non_git_subpath_do_not_trigger_false_mixup(
    client: TestClient,
    temp_db: Path,
    admin_headers: dict[str, str],
    tmp_path: Path,
):
    repo = tmp_path / "monorepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "backend" / "app").mkdir(parents=True)
    (repo / "frontend" / "src").mkdir(parents=True)

    conn = sqlite3.connect(str(temp_db))
    try:
        pid1 = conn.execute(
            "INSERT INTO projects (name, slug, root_path) VALUES ('Monorepo', 'monorepo', ?)",
            (os.path.realpath(str(repo)),),
        ).lastrowid
        conn.execute(
            "INSERT INTO agent_sessions (session_id, project_id, cwd) VALUES ('g1', ?, ?), ('g2', ?, ?)",
            (pid1, str(repo / "backend" / "app"), pid1, str(repo / "frontend" / "src")),
        )

        # Non-git project with sessions in root and a child subdir
        pid2 = conn.execute(
            "INSERT INTO projects (name, slug, root_path) VALUES ('Plain', 'plain', '/w/plain')",
        ).lastrowid
        conn.execute(
            "INSERT INTO agent_sessions (session_id, project_id, cwd) VALUES ('n1', ?, '/w/plain'), ('n2', ?, '/w/plain/src')",
            (pid2, pid2),
        )
        conn.commit()
    finally:
        conn.close()

    res = client.get("/api/v1/projects/mixups", headers=admin_headers).json()
    assert res["count"] == 0


def test_project_update_root_path_and_split_error_handling(
    client: TestClient,
    temp_db: Path,
    admin_headers: dict[str, str],
):
    p1 = client.post(
        "/api/v1/projects/",
        headers=admin_headers,
        json={"name": "Alpha", "slug": "alpha", "root_path": "/w/alpha"},
    ).json()
    p2 = client.post(
        "/api/v1/projects/",
        headers=admin_headers,
        json={"name": "Beta", "slug": "beta"},
    ).json()

    # Updating p2 to p1's root_path returns 409 Conflict
    conflict = client.put(
        f"/api/v1/projects/{p2['id']}",
        headers=admin_headers,
        json={"root_path": "/w/alpha/"},
    )
    assert conflict.status_code == 409

    # Updating p2 to a unique root_path succeeds, and "" clears it
    updated = client.put(
        f"/api/v1/projects/{p2['id']}",
        headers=admin_headers,
        json={"root_path": "/w/beta/"},
    )
    assert updated.status_code == 200
    assert updated.json()["root_path"] == "/w/beta"

    cleared = client.put(
        f"/api/v1/projects/{p2['id']}",
        headers=admin_headers,
        json={"root_path": ""},
    )
    assert cleared.status_code == 200
    assert cleared.json()["root_path"] is None

    # Seed a mismatched session on p1 (stored root is /w/alpha, session is /w/beta)
    conn = sqlite3.connect(str(temp_db))
    conn.execute(
        "INSERT INTO agent_sessions (session_id, project_id, cwd) VALUES ('mismatch-1', ?, '/w/beta')",
        (p1["id"],),
    )
    conn.commit()
    conn.close()

    # Mixups detects stored-root vs session-root disagreement even with 0 sessions on /w/alpha
    mixups = client.get("/api/v1/projects/mixups", headers=admin_headers).json()
    assert mixups["count"] == 1
    assert mixups["data"][0]["project_id"] == p1["id"]

    # Validation errors on split
    assert client.post(
        f"/api/v1/projects/{p1['id']}/split",
        headers=admin_headers,
        json={"root_path": "/w/nonexistent"},
    ).status_code == 422

    assert client.post(
        f"/api/v1/projects/{p1['id']}/split",
        headers=admin_headers,
        json={"root_path": "/w/beta", "target_project_id": p1["id"]},
    ).status_code == 422

    assert client.post(
        f"/api/v1/projects/{p1['id']}/split",
        headers=admin_headers,
        json={"root_path": "/w/beta", "target_project_id": 999999},
    ).status_code == 404

    # Splitting into existing unbound target_project_id moves session & binds target root_path
    moved = client.post(
        f"/api/v1/projects/{p1['id']}/split",
        headers=admin_headers,
        json={"root_path": "/w/beta", "target_project_id": p2["id"]},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["created_target_project"] is False
    assert moved.json()["target_project"]["id"] == p2["id"]
    assert moved.json()["target_project"]["root_path"] == "/w/beta"
    assert moved.json()["sessions_moved"] == 1
    assert client.get("/api/v1/projects/mixups", headers=admin_headers).json()["count"] == 0


def test_nested_git_submodule_is_flagged_as_distinct_root(
    client: TestClient,
    temp_db: Path,
    admin_headers: dict[str, str],
    tmp_path: Path,
):
    parent = tmp_path / "parent-repo"
    submod = parent / "vendor" / "child-repo"
    (parent / ".git").mkdir(parents=True)
    submod.mkdir(parents=True)
    (submod / ".git").write_text("gitdir: ../../.git/modules/vendor/child-repo\n")

    conn = sqlite3.connect(str(temp_db))
    pid = conn.execute(
        "INSERT INTO projects (name, slug, root_path) VALUES ('Parent', 'parent', ?)",
        (os.path.realpath(str(parent)),),
    ).lastrowid
    conn.execute(
        "INSERT INTO agent_sessions (session_id, project_id, cwd) VALUES ('s-par', ?, ?), ('s-sub', ?, ?)",
        (pid, str(parent), pid, str(submod)),
    )
    conn.commit()
    conn.close()

    mixups = client.get("/api/v1/projects/mixups", headers=admin_headers).json()
    assert mixups["count"] == 1
    assert mixups["data"][0]["root_count"] == 2

