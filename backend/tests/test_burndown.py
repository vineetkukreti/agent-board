from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
from fastapi.testclient import TestClient

from app.database import init_db
from app.main import app
from app.services.burndown_service import (
    build_burndown,
    run_daily_snapshot_loop,
    take_daily_snapshots,
    take_sprint_snapshot,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_project(client: TestClient, headers: dict[str, str], name: str = "Burndown Project") -> int:
    slug = name.lower().replace(" ", "-")
    resp = client.post(
        "/api/v1/projects/",
        json={"name": name, "slug": slug, "description": "Test project"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _create_sprint(
    client: TestClient,
    headers: dict[str, str],
    project_id: int,
    *,
    name: str = "Sprint 1",
    status: str = "planning",
    start_date: str | None = "2026-12-01",
    end_date: str | None = "2026-12-05",
) -> int:
    resp = client.post(
        "/api/v1/sprints/",
        json={
            "name": name,
            "project_id": project_id,
            "status": status,
            "start_date": start_date,
            "end_date": end_date,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _insert_ticket(
    db_path: Path,
    *,
    project_id: int,
    sprint_id: int,
    title: str,
    status: str,
) -> int:
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO tickets (title, status, priority, project_id, sprint_id) VALUES (?, ?, 'p2', ?, ?)",
            (title, status, project_id, sprint_id),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema & migration tests
# ---------------------------------------------------------------------------


def test_legacy_db_migration_adds_cancelled_column(tmp_path: Path, monkeypatch):
    """Existing databases without sprint_snapshots.cancelled migrate cleanly."""
    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("DB_PATH", str(db_path))

    # Build a legacy database with the pre-cancelled sprint_snapshots schema
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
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
        CREATE TABLE sprints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            goal TEXT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'planning',
            start_date TEXT,
            end_date TEXT,
            metadata TEXT DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE sprint_snapshots (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            sprint_id   INTEGER NOT NULL REFERENCES sprints(id) ON DELETE CASCADE,
            date        TEXT    NOT NULL,
            todo        INTEGER NOT NULL DEFAULT 0,
            in_progress INTEGER NOT NULL DEFAULT 0,
            review      INTEGER NOT NULL DEFAULT 0,
            done        INTEGER NOT NULL DEFAULT 0,
            blocked     INTEGER NOT NULL DEFAULT 0,
            total       INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT,
            UNIQUE(sprint_id, date)
        );
        INSERT INTO projects (id, name, slug) VALUES (1, 'Legacy', 'legacy');
        INSERT INTO sprints (id, name, project_id, status, start_date, end_date)
            VALUES (1, 'Legacy Sprint', 1, 'active', '2026-12-01', '2026-12-04');
        -- Legacy snapshot with 3 done and 3 cancelled (cancelled wasn't stored, total was 6)
        INSERT INTO sprint_snapshots (sprint_id, date, todo, in_progress, review, done, blocked, total)
            VALUES (1, '2026-12-01', 0, 0, 0, 3, 0, 6);
        """
    )
    conn.commit()
    conn.close()

    # Running init_db twice must be idempotent and add the cancelled column
    asyncio.run(init_db())
    asyncio.run(init_db())

    conn = sqlite3.connect(db_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(sprint_snapshots)").fetchall()}
    conn.close()
    assert "cancelled" in cols

    async def _check_burndown():
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            return await build_burndown(db, 1)

    burndown = asyncio.run(_check_burndown())
    assert burndown is not None
    # Even for legacy rows, remaining uses open statuses (0), not total - done (3)
    assert burndown["actual"][0]["remaining"] == 0
    assert burndown["ideal"][0]["remaining"] == 3.0


# ---------------------------------------------------------------------------
# Cancelled ticket & remaining math tests
# ---------------------------------------------------------------------------


def test_cancelled_tickets_stored_separately_and_excluded_from_remaining(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    """With 3 done and 3 cancelled tickets, remaining must be 0 and cancelled must be 3."""
    project_id = _create_project(client, admin_headers)
    sprint_id = _create_sprint(
        client,
        admin_headers,
        project_id,
        status="active",
        start_date="2026-12-01",
        end_date="2026-12-04",
    )

    for i in range(3):
        _insert_ticket(isolated_db, project_id=project_id, sprint_id=sprint_id, title=f"Done {i}", status="done")
        _insert_ticket(isolated_db, project_id=project_id, sprint_id=sprint_id, title=f"Cancelled {i}", status="cancelled")

    snap_resp = client.post(f"/api/v1/sprints/{sprint_id}/snapshot", headers=admin_headers)
    assert snap_resp.status_code == 200, snap_resp.text
    snap = snap_resp.json()
    assert snap["ok"] is True
    assert snap["done"] == 3
    assert snap["cancelled"] == 3
    assert snap["total"] == 6
    assert snap["remaining"] == 0

    # Verify DB column directly
    conn = sqlite3.connect(isolated_db)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT todo, in_progress, review, done, blocked, cancelled, total FROM sprint_snapshots WHERE sprint_id = ?",
        (sprint_id,),
    ).fetchone()
    conn.close()
    assert dict(row) == {
        "todo": 0,
        "in_progress": 0,
        "review": 0,
        "done": 3,
        "blocked": 0,
        "cancelled": 3,
        "total": 6,
    }

    bd_resp = client.get(f"/api/v1/sprints/{sprint_id}/burndown")
    assert bd_resp.status_code == 200, bd_resp.text
    bd = bd_resp.json()
    assert len(bd["actual"]) == 1
    assert bd["actual"][0]["remaining"] == 0
    assert bd["actual"][0]["cancelled"] == 3
    assert bd["actual"][0]["done"] == 3
    assert bd["actual"][0]["total"] == 6
    assert bd["actual"][0]["missing"] is False
    # Ideal scope starts at non-cancelled tickets (3), not total (6)
    assert bd["ideal"][0]["remaining"] == 3.0
    assert bd["ideal"][-1]["remaining"] == 0.0


def test_remaining_counts_all_open_statuses_only(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    project_id = _create_project(client, admin_headers, name="Mixed Statuses")
    sprint_id = _create_sprint(
        client,
        admin_headers,
        project_id,
        status="active",
        start_date="2026-12-01",
        end_date="2026-12-06",
    )

    for status_name in ("todo", "in_progress", "review", "blocked", "done", "cancelled"):
        _insert_ticket(
            isolated_db,
            project_id=project_id,
            sprint_id=sprint_id,
            title=f"Ticket {status_name}",
            status=status_name,
        )

    snap_resp = client.post(f"/api/v1/sprints/{sprint_id}/snapshot", headers=admin_headers)
    assert snap_resp.status_code == 200
    assert snap_resp.json()["remaining"] == 4
    assert snap_resp.json()["cancelled"] == 1

    bd = client.get(f"/api/v1/sprints/{sprint_id}/burndown").json()
    assert bd["actual"][0]["remaining"] == 4
    assert bd["actual"][0]["cancelled"] == 1
    assert bd["ideal"][0]["remaining"] == 5.0


# ---------------------------------------------------------------------------
# Gap handling & edge cases
# ---------------------------------------------------------------------------


def test_burndown_marks_missing_days_as_explicit_gaps(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    project_id = _create_project(client, admin_headers, name="Gap Project")
    sprint_id = _create_sprint(
        client,
        admin_headers,
        project_id,
        status="active",
        start_date="2026-12-01",
        end_date="2026-12-05",
    )

    conn = sqlite3.connect(isolated_db)
    conn.executemany(
        """
        INSERT INTO sprint_snapshots
            (sprint_id, date, todo, in_progress, review, done, blocked, cancelled, total, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """,
        [
            (sprint_id, "2026-12-01", 4, 1, 0, 0, 0, 1, 6),  # remaining = 5
            # 2026-12-02 and 2026-12-03 intentionally missing (server offline)
            (sprint_id, "2026-12-04", 1, 1, 0, 3, 0, 1, 6),  # remaining = 2
        ],
    )
    conn.commit()
    conn.close()

    resp = client.get(f"/api/v1/sprints/{sprint_id}/burndown")
    assert resp.status_code == 200
    data = resp.json()

    assert data["has_gaps"] is True
    assert data["gap_dates"] == ["2026-12-02", "2026-12-03"]

    by_date = {row["date"]: row for row in data["actual"]}
    assert list(by_date.keys()) == ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
    assert by_date["2026-12-01"]["remaining"] == 5
    assert by_date["2026-12-01"]["missing"] is False
    assert by_date["2026-12-02"]["remaining"] is None
    assert by_date["2026-12-02"]["missing"] is True
    assert by_date["2026-12-03"]["remaining"] is None
    assert by_date["2026-12-03"]["missing"] is True
    assert by_date["2026-12-04"]["remaining"] == 2
    assert by_date["2026-12-04"]["missing"] is False


def test_burndown_contiguous_days_have_no_gaps(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    project_id = _create_project(client, admin_headers, name="Contiguous Project")
    sprint_id = _create_sprint(client, admin_headers, project_id, status="active")

    conn = sqlite3.connect(isolated_db)
    conn.executemany(
        """
        INSERT INTO sprint_snapshots
            (sprint_id, date, todo, in_progress, review, done, blocked, cancelled, total, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """,
        [
            (sprint_id, "2026-12-01", 3, 0, 0, 0, 0, 0, 3),
            (sprint_id, "2026-12-02", 2, 0, 0, 1, 0, 0, 3),
            (sprint_id, "2026-12-03", 0, 0, 0, 3, 0, 0, 3),
        ],
    )
    conn.commit()
    conn.close()

    data = client.get(f"/api/v1/sprints/{sprint_id}/burndown").json()
    assert data["has_gaps"] is False
    assert data["gap_dates"] == []
    assert [r["remaining"] for r in data["actual"]] == [3, 2, 0]
    assert all(r["missing"] is False for r in data["actual"])


def test_burndown_handles_malformed_and_single_day_dates(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    project_id = _create_project(client, admin_headers, name="Date Edge Cases")
    bad_sprint = _create_sprint(
        client,
        admin_headers,
        project_id,
        name="Malformed Dates",
        status="active",
        start_date="not-a-date",
        end_date="2026-12-10",
    )
    _insert_ticket(isolated_db, project_id=project_id, sprint_id=bad_sprint, title="T1", status="todo")
    client.post(f"/api/v1/sprints/{bad_sprint}/snapshot", headers=admin_headers)

    resp = client.get(f"/api/v1/sprints/{bad_sprint}/burndown")
    assert resp.status_code == 200
    assert resp.json()["ideal"] == []
    assert len(resp.json()["actual"]) == 1

    single_day_sprint = _create_sprint(
        client,
        admin_headers,
        project_id,
        name="One Day Sprint",
        status="planning",
        start_date="2026-12-05",
        end_date="2026-12-05",
    )
    _insert_ticket(isolated_db, project_id=project_id, sprint_id=single_day_sprint, title="T2", status="todo")
    client.post(f"/api/v1/sprints/{single_day_sprint}/snapshot", headers=admin_headers)

    resp2 = client.get(f"/api/v1/sprints/{single_day_sprint}/burndown")
    assert resp2.status_code == 200
    assert resp2.json()["ideal"] == [{"date": "2026-12-05", "remaining": 1.0}]


# ---------------------------------------------------------------------------
# Automated daily snapshot & lifecycle tests
# ---------------------------------------------------------------------------


def test_take_daily_snapshots_only_active_and_once_per_day(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    p1 = _create_project(client, admin_headers, name="Proj Active 1")
    p2 = _create_project(client, admin_headers, name="Proj Active 2")

    s_planning = _create_sprint(client, admin_headers, p1, name="Planning", status="planning")
    s_active = _create_sprint(client, admin_headers, p1, name="Active", status="active")
    s_completed = _create_sprint(client, admin_headers, p2, name="Completed", status="completed")
    s_cancelled = _create_sprint(client, admin_headers, p2, name="Cancelled", status="cancelled")

    for sid in (s_planning, s_active, s_completed, s_cancelled):
        _insert_ticket(isolated_db, project_id=p1 if sid in (s_planning, s_active) else p2, sprint_id=sid, title="Work", status="todo")

    async def _run_day(day: str):
        async with aiosqlite.connect(isolated_db) as db:
            db.row_factory = aiosqlite.Row
            return await take_daily_snapshots(db, snapshot_date=day, only_if_missing=True)

    # First run on day 1 takes snapshot for active sprint only
    res1 = asyncio.run(_run_day("2026-12-10"))
    assert res1["active_sprints"] == 1
    assert res1["taken"] == 1
    assert res1["skipped"] == 0
    assert res1["sprint_ids"] == [s_active]

    # Second run on the same day skips it (at most one auto snapshot per day)
    res2 = asyncio.run(_run_day("2026-12-10"))
    assert res2["taken"] == 0
    assert res2["skipped"] == 1

    # Next UTC day takes a new snapshot
    res3 = asyncio.run(_run_day("2026-12-11"))
    assert res3["taken"] == 1
    assert res3["skipped"] == 0

    # Non-active sprints never received automatic snapshots
    conn = sqlite3.connect(isolated_db)
    rows = conn.execute("SELECT sprint_id, date FROM sprint_snapshots ORDER BY date").fetchall()
    conn.close()
    assert rows == [(s_active, "2026-12-10"), (s_active, "2026-12-11")]


def test_lifespan_background_task_records_daily_snapshot_automatically(
    tmp_path: Path, monkeypatch
):
    """Starting the FastAPI app automatically snapshots active sprints for today."""
    db_path = tmp_path / "lifespan.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("BURNDOWN_SNAPSHOT_ENABLED", "false")

    # Seed DB with an active sprint and tickets before starting the background task
    with TestClient(app) as setup_client:
        resp = setup_client.post(
            "/api/v1/auth/setup",
            json={"username": "admin", "password": "password123"},
        )
        headers = {"Authorization": f"Bearer {resp.json()['token']}"}
        project_id = _create_project(setup_client, headers, name="Auto Snap Proj")
        sprint_id = _create_sprint(setup_client, headers, project_id, status="active")
        _insert_ticket(db_path, project_id=project_id, sprint_id=sprint_id, title="Open", status="in_progress")
        _insert_ticket(db_path, project_id=project_id, sprint_id=sprint_id, title="Drop", status="cancelled")

    # Now start the app with the daily snapshot background task enabled
    monkeypatch.setenv("BURNDOWN_SNAPSHOT_ENABLED", "true")
    monkeypatch.setenv("BURNDOWN_SNAPSHOT_CHECK_INTERVAL_SECONDS", "60")

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with TestClient(app) as live_client:
        # Poll briefly for the startup pass of the background task to commit
        deadline = time.monotonic() + 3.0
        actual = []
        while time.monotonic() < deadline:
            bd = live_client.get(f"/api/v1/sprints/{sprint_id}/burndown").json()
            if bd["actual"]:
                actual = bd["actual"]
                break
            time.sleep(0.05)

    assert len(actual) == 1
    assert actual[0]["date"] == today
    assert actual[0]["remaining"] == 1
    assert actual[0]["cancelled"] == 1
    assert actual[0]["total"] == 2


def test_background_loop_stops_promptly_on_stop_event(isolated_db: Path):
    asyncio.run(init_db())

    async def _exercise():
        stop_event = asyncio.Event()
        task = asyncio.create_task(run_daily_snapshot_loop(stop_event, interval_seconds=3600))
        await asyncio.sleep(0.05)
        stop_event.set()
        await asyncio.wait_for(task, timeout=1.0)

    asyncio.run(_exercise())


def test_activate_and_complete_sprint_record_snapshots(
    client: TestClient, admin_headers: dict[str, str], isolated_db: Path
):
    project_id = _create_project(client, admin_headers, name="Lifecycle Snap")
    sprint_id = _create_sprint(client, admin_headers, project_id, status="planning")
    t1 = _insert_ticket(isolated_db, project_id=project_id, sprint_id=sprint_id, title="Task 1", status="todo")
    t2 = _insert_ticket(isolated_db, project_id=project_id, sprint_id=sprint_id, title="Task 2", status="todo")

    # Activate records baseline snapshot immediately
    act = client.post(f"/api/v1/sprints/{sprint_id}/activate", headers=admin_headers)
    assert act.status_code == 200, act.text

    bd1 = client.get(f"/api/v1/sprints/{sprint_id}/burndown").json()
    assert len(bd1["actual"]) == 1
    assert bd1["actual"][0]["remaining"] == 2

    # Finish one ticket and cancel the other, then complete the sprint
    conn = sqlite3.connect(isolated_db)
    conn.execute("UPDATE tickets SET status = 'done' WHERE id = ?", (t1,))
    conn.execute("UPDATE tickets SET status = 'cancelled' WHERE id = ?", (t2,))
    conn.commit()
    conn.close()

    comp = client.post(f"/api/v1/sprints/{sprint_id}/complete", headers=admin_headers)
    assert comp.status_code == 200, comp.text

    bd2 = client.get(f"/api/v1/sprints/{sprint_id}/burndown").json()
    assert len(bd2["actual"]) == 1
    assert bd2["actual"][0]["remaining"] == 0
    assert bd2["actual"][0]["done"] == 1
    assert bd2["actual"][0]["cancelled"] == 1


# ---------------------------------------------------------------------------
# Auth & error handling tests
# ---------------------------------------------------------------------------


def test_snapshot_requires_auth_and_handles_missing_sprint(
    client: TestClient, admin_headers: dict[str, str]
):
    project_id = _create_project(client, admin_headers, name="Auth Snap")
    sprint_id = _create_sprint(client, admin_headers, project_id, status="active")

    # Unauthenticated request rejected
    unauth = client.post(f"/api/v1/sprints/{sprint_id}/snapshot")
    assert unauth.status_code == 401

    # Missing sprint returns 404
    missing_snap = client.post("/api/v1/sprints/999999/snapshot", headers=admin_headers)
    assert missing_snap.status_code == 404
    missing_bd = client.get("/api/v1/sprints/999999/burndown")
    assert missing_bd.status_code == 404

    # Agent API key also works for taking a snapshot
    agent_resp = client.post(
        "/api/v1/agents/register",
        json={"name": "snap-agent", "display_name": "Snap Agent"},
        headers=admin_headers,
    )
    assert agent_resp.status_code == 201, agent_resp.text
    api_key = agent_resp.json()["api_key"]

    agent_snap = client.post(
        f"/api/v1/sprints/{sprint_id}/snapshot",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert agent_snap.status_code == 200
    assert agent_snap.json()["ok"] is True
