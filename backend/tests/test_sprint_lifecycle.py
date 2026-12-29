"""Tests for sprint auto-closing prevention, weekly auto-sprints, and one-ticket sprint review."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from tests.conftest import make_async_client


async def _register_and_finish(
    client,
    headers: dict,
    *,
    agent_name: str,
    task_title: str,
    cwd: str,
    session_id: str,
    task_description: str = "",
) -> tuple[dict, dict]:
    reg = await client.post(
        "/api/v1/tracking/auto-register",
        headers=headers,
        json={
            "agent_name": agent_name,
            "task_title": task_title,
            "task_description": task_description or task_title,
            "cwd": cwd,
            "session_id": session_id,
        },
    )
    assert reg.status_code == 201, reg.text
    reg_data = reg.json()

    end = await client.post(
        f"/api/v1/tracking/sessions/{session_id}/end",
        headers=headers,
        json={"status": "completed", "summary": f"Finished {task_title}"},
    )
    assert end.status_code == 200, end.text
    return reg_data, end.json()


def test_five_sequential_tasks_reuse_one_weekly_auto_sprint(test_db, freeze_utc, tmp_path: Path):
    """Five sequential tasks in the same week share one active auto sprint instead of creating five."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))  # ISO week 2026-W53
    cwd = str(tmp_path / "alpha-service")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            sprint_ids = set()
            project_id = None
            last_end = None

            for idx in range(1, 6):
                reg, end = await _register_and_finish(
                    client,
                    headers,
                    agent_name="dev-agent",
                    task_title=f"Sequential task {idx}",
                    cwd=cwd,
                    session_id=f"seq-session-{idx}",
                )
                project_id = reg["project_id"]
                sprint_ids.add(reg["sprint_id"])
                last_end = end

                # Never auto-closed after a finished task
                assert end["sprint_completed"] is False
                assert end["sprint_all_tickets_done"] is True
                assert end["sprint_notice"] == "All current tickets are done"

            assert len(sprint_ids) == 1
            sprint_id = next(iter(sprint_ids))

            sprints_resp = await client.get(f"/api/v1/sprints/?project_id={project_id}")
            assert sprints_resp.status_code == 200
            sprints = sprints_resp.json()["data"]
            assert len(sprints) == 1

            sprint = sprints[0]
            assert sprint["id"] == sprint_id
            assert sprint["status"] == "active"
            assert sprint["end_date"] is None
            assert sprint["ticket_count"] == 5
            assert sprint["done_ticket_count"] == 5
            assert sprint["open_ticket_count"] == 0
            assert sprint["is_auto_sprint"] is True
            assert sprint["all_current_tickets_done"] is True
            assert sprint["ready_to_close"] is True
            assert sprint["status_notice"] == "All current tickets are done"
            assert "2026-W53" in sprint["name"]
            assert last_end["sprint_id"] == sprint_id

            # A person can still close the sprint explicitly when ready
            complete_resp = await client.post(
                f"/api/v1/sprints/{sprint_id}/complete", headers=headers
            )
            assert complete_resp.status_code == 200
            assert complete_resp.json()["status"] == "completed"

    asyncio.run(scenario())


def test_planned_sprint_release_1_not_closed_before_end_date(test_db, freeze_utc, tmp_path: Path):
    """A planned sprint ('Release 1' ending 2027-01-15) stays active after its first ticket finishes."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))
    cwd = str(tmp_path / "release-app")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            proj = await client.post(
                "/api/v1/projects/",
                headers=headers,
                json={"name": "Release App", "slug": "release-app"},
            )
            assert proj.status_code == 201, proj.text
            project_id = proj.json()["id"]

            sp = await client.post(
                "/api/v1/sprints/",
                headers=headers,
                json={
                    "name": "Release 1",
                    "goal": "Ship v1",
                    "project_id": project_id,
                    "status": "active",
                    "start_date": "2026-12-28",
                    "end_date": "2027-01-15",
                },
            )
            assert sp.status_code == 201, sp.text
            release_1_id = sp.json()["id"]

            # First ticket completes well before 2027-01-15
            reg1, end1 = await _register_and_finish(
                client,
                headers,
                agent_name="dev-agent",
                task_title="First ticket in Release 1",
                cwd=cwd,
                session_id="rel1-session-1",
            )
            assert reg1["sprint_id"] == release_1_id
            assert end1["sprint_completed"] is False
            assert end1["sprint_all_tickets_done"] is True
            assert end1["sprint_notice"] == "All current tickets are done"

            # Sprint detail & board both keep status='active' and show the notice
            detail = (await client.get(f"/api/v1/sprints/{release_1_id}")).json()
            assert detail["status"] == "active"
            assert detail["all_current_tickets_done"] is True
            assert detail["ready_to_close"] is True
            assert detail["is_past_end_date"] is False
            assert detail["status_notice"] == "All current tickets are done"

            board = (await client.get(f"/api/v1/sprints/{release_1_id}/board")).json()
            assert board["sprint_status"] == "active"
            assert board["all_current_tickets_done"] is True
            assert board["ready_to_close"] is True
            assert board["status_notice"] == "All current tickets are done"

            # Second ticket starts — must go into Release 1, NOT a new Auto Sprint
            reg2 = await client.post(
                "/api/v1/tracking/auto-register",
                headers=headers,
                json={
                    "agent_name": "dev-agent",
                    "task_title": "Second ticket in Release 1",
                    "task_description": "Implement second feature",
                    "cwd": cwd,
                    "session_id": "rel1-session-2",
                },
            )
            assert reg2.status_code == 201
            assert reg2.json()["sprint_id"] == release_1_id

            # While ticket 2 is in progress, notice clears
            mid_detail = (await client.get(f"/api/v1/sprints/{release_1_id}")).json()
            assert mid_detail["all_current_tickets_done"] is False
            assert mid_detail["ready_to_close"] is False
            assert mid_detail["status_notice"] is None

            end2 = await client.post(
                "/api/v1/tracking/sessions/rel1-session-2/end",
                headers=headers,
                json={"status": "completed", "summary": "Done"},
            )
            assert end2.status_code == 200
            assert end2.json()["sprint_completed"] is False

            # Only Release 1 exists; no Auto Sprint was spawned
            all_sprints = (await client.get(f"/api/v1/sprints/?project_id={project_id}")).json()["data"]
            assert len(all_sprints) == 1
            assert all_sprints[0]["name"] == "Release 1"
            assert all_sprints[0]["status"] == "active"
            assert all_sprints[0]["ticket_count"] == 2
            assert all_sprints[0]["done_ticket_count"] == 2

    asyncio.run(scenario())


def test_sprint_on_exact_end_date_stays_active(test_db, freeze_utc, tmp_path: Path):
    """A sprint on its exact end_date is not past its end date and must not auto-close."""
    freeze_utc(datetime(2027, 1, 15, 22, 0, 0, tzinfo=timezone.utc))
    cwd = str(tmp_path / "boundary-app")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            proj = (
                await client.post(
                    "/api/v1/projects/",
                    headers=headers,
                    json={"name": "Boundary App", "slug": "boundary-app"},
                )
            ).json()
            sp = (
                await client.post(
                    "/api/v1/sprints/",
                    headers=headers,
                    json={
                        "name": "Boundary Sprint",
                        "project_id": proj["id"],
                        "status": "active",
                        "start_date": "2027-01-01",
                        "end_date": "2027-01-15",
                    },
                )
            ).json()

            _, end = await _register_and_finish(
                client,
                headers,
                agent_name="dev-agent",
                task_title="Final day task",
                cwd=cwd,
                session_id="boundary-sess-1",
            )
            assert end["sprint_completed"] is False
            detail = (await client.get(f"/api/v1/sprints/{sp['id']}")).json()
            assert detail["status"] == "active"
            assert detail["is_past_end_date"] is False
            assert detail["ready_to_close"] is True

    asyncio.run(scenario())


def test_sprint_past_end_date_completes_only_when_all_tickets_done(
    test_db, freeze_utc, tmp_path: Path
):
    """A sprint strictly past end_date stays open while tickets remain, then completes once all finish."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))
    cwd = str(tmp_path / "expired-app")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            proj = (
                await client.post(
                    "/api/v1/projects/",
                    headers=headers,
                    json={"name": "Expired App", "slug": "expired-app"},
                )
            ).json()
            project_id = proj["id"]

            sp = (
                await client.post(
                    "/api/v1/sprints/",
                    headers=headers,
                    json={
                        "name": "Release 0",
                        "project_id": project_id,
                        "status": "active",
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-20",
                    },
                )
            ).json()
            sprint_id = sp["id"]

            # Register two concurrent tickets inside the expired sprint
            r1 = (
                await client.post(
                    "/api/v1/tracking/auto-register",
                    headers=headers,
                    json={
                        "agent_name": "agent-a",
                        "task_title": "Straggler 1",
                        "cwd": cwd,
                        "session_id": "exp-1",
                    },
                )
            ).json()
            r2 = (
                await client.post(
                    "/api/v1/tracking/auto-register",
                    headers=headers,
                    json={
                        "agent_name": "agent-b",
                        "task_title": "Straggler 2",
                        "cwd": cwd,
                        "session_id": "exp-2",
                    },
                )
            ).json()
            assert r1["sprint_id"] == sprint_id
            assert r2["sprint_id"] == sprint_id

            # First finishes -> second still open -> sprint stays active
            e1 = (
                await client.post(
                    "/api/v1/tracking/sessions/exp-1/end",
                    headers=headers,
                    json={"status": "completed", "summary": "Done 1"},
                )
            ).json()
            assert e1["sprint_completed"] is False
            detail_mid = (await client.get(f"/api/v1/sprints/{sprint_id}")).json()
            assert detail_mid["status"] == "active"
            assert detail_mid["is_past_end_date"] is True
            assert detail_mid["all_current_tickets_done"] is False

            # Second finishes -> 0 open tickets and today > end_date -> sprint auto-completes
            e2 = (
                await client.post(
                    "/api/v1/tracking/sessions/exp-2/end",
                    headers=headers,
                    json={"status": "completed", "summary": "Done 2"},
                )
            ).json()
            assert e2["sprint_completed"] is True
            detail_done = (await client.get(f"/api/v1/sprints/{sprint_id}")).json()
            assert detail_done["status"] == "completed"

            # Next incoming task gets a fresh weekly auto sprint rather than the completed one
            r3 = (
                await client.post(
                    "/api/v1/tracking/auto-register",
                    headers=headers,
                    json={
                        "agent_name": "agent-c",
                        "task_title": "Next sprint work",
                        "cwd": cwd,
                        "session_id": "exp-3",
                    },
                )
            ).json()
            assert r3["sprint_id"] != sprint_id

    asyncio.run(scenario())


def test_two_agents_starting_and_finishing_together(test_db, freeze_utc, tmp_path: Path):
    """Two agents registering and finishing concurrently share one sprint and never race or corrupt state."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))
    cwd_auto = str(tmp_path / "concurrent-auto")
    cwd_past = str(tmp_path / "concurrent-past")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            # 1. Two agents concurrently auto-register on a brand-new project
            reg_a, reg_b = await asyncio.gather(
                client.post(
                    "/api/v1/tracking/auto-register",
                    headers=headers,
                    json={
                        "agent_name": "worker-1",
                        "task_title": "Concurrent task A",
                        "cwd": cwd_auto,
                        "session_id": "conc-auto-a",
                    },
                ),
                client.post(
                    "/api/v1/tracking/auto-register",
                    headers=headers,
                    json={
                        "agent_name": "worker-2",
                        "task_title": "Concurrent task B",
                        "cwd": cwd_auto,
                        "session_id": "conc-auto-b",
                    },
                ),
            )
            assert reg_a.status_code == 201, reg_a.text
            assert reg_b.status_code == 201, reg_b.text
            assert reg_a.json()["sprint_id"] == reg_b.json()["sprint_id"]
            auto_sprint_id = reg_a.json()["sprint_id"]

            # 2. Both agents finish at the same time — auto sprint must stay active
            end_a, end_b = await asyncio.gather(
                client.post(
                    "/api/v1/tracking/sessions/conc-auto-a/end",
                    headers=headers,
                    json={"status": "completed", "summary": "A done"},
                ),
                client.post(
                    "/api/v1/tracking/sessions/conc-auto-b/end",
                    headers=headers,
                    json={"status": "completed", "summary": "B done"},
                ),
            )
            assert end_a.status_code == 200, end_a.text
            assert end_b.status_code == 200, end_b.text
            assert end_a.json()["sprint_completed"] is False
            assert end_b.json()["sprint_completed"] is False

            detail = (await client.get(f"/api/v1/sprints/{auto_sprint_id}")).json()
            assert detail["status"] == "active"
            assert detail["ticket_count"] == 2
            assert detail["done_ticket_count"] == 2
            assert detail["all_current_tickets_done"] is True
            assert detail["status_notice"] == "All current tickets are done"

            # 3. Two agents finishing together in a sprint past its end date -> closes cleanly once
            proj = (
                await client.post(
                    "/api/v1/projects/",
                    headers=headers,
                    json={"name": "Concurrent Past", "slug": "concurrent-past"},
                )
            ).json()
            past_sp = (
                await client.post(
                    "/api/v1/sprints/",
                    headers=headers,
                    json={
                        "name": "Past Concurrent Sprint",
                        "project_id": proj["id"],
                        "status": "active",
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-20",
                    },
                )
            ).json()
            past_id = past_sp["id"]

            r1 = await client.post(
                "/api/v1/tracking/auto-register",
                headers=headers,
                json={
                    "agent_name": "worker-1",
                    "task_title": "Past A",
                    "cwd": cwd_past,
                    "session_id": "conc-past-a",
                },
            )
            r2 = await client.post(
                "/api/v1/tracking/auto-register",
                headers=headers,
                json={
                    "agent_name": "worker-2",
                    "task_title": "Past B",
                    "cwd": cwd_past,
                    "session_id": "conc-past-b",
                },
            )
            assert r1.json()["sprint_id"] == past_id
            assert r2.json()["sprint_id"] == past_id

            e1, e2 = await asyncio.gather(
                client.post(
                    "/api/v1/tracking/sessions/conc-past-a/end",
                    headers=headers,
                    json={"status": "completed", "summary": "Past A done"},
                ),
                client.post(
                    "/api/v1/tracking/sessions/conc-past-b/end",
                    headers=headers,
                    json={"status": "completed", "summary": "Past B done"},
                ),
            )
            assert e1.status_code == 200, e1.text
            assert e2.status_code == 200, e2.text

            past_detail = (await client.get(f"/api/v1/sprints/{past_id}")).json()
            assert past_detail["status"] == "completed"

            # Verify activity_log recorded sprint.completed exactly once
            conn = sqlite3.connect(str(test_db["db_path"]))
            count = conn.execute(
                "SELECT COUNT(*) FROM activity_log WHERE event_type = 'sprint.completed' AND entity_id = ?",
                (past_id,),
            ).fetchone()[0]
            conn.close()
            assert count == 1

    asyncio.run(scenario())


def test_weekly_auto_sprint_rolls_over_next_week_and_isolates_projects(
    test_db, freeze_utc, tmp_path: Path
):
    """Auto sprints without end dates reuse one per project per ISO week, and start fresh next week."""
    headers = test_db["headers"]
    cwd_a = str(tmp_path / "proj-a")
    cwd_b = str(tmp_path / "proj-b")

    async def scenario():
        async with make_async_client() as client:
            # Week 52 (2026-12-22)
            freeze_utc(datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc))
            reg_a1, _ = await _register_and_finish(
                client, headers, agent_name="dev", task_title="A W52-1", cwd=cwd_a, session_id="a-w52-1"
            )
            reg_a2, _ = await _register_and_finish(
                client, headers, agent_name="dev", task_title="A W52-2", cwd=cwd_a, session_id="a-w52-2"
            )
            reg_b1, _ = await _register_and_finish(
                client, headers, agent_name="dev", task_title="B W52-1", cwd=cwd_b, session_id="b-w52-1"
            )
            assert reg_a1["sprint_id"] == reg_a2["sprint_id"]
            assert reg_b1["sprint_id"] != reg_a1["sprint_id"]

            # Next week: Week 53 (2026-12-29)
            freeze_utc(datetime(2026, 12, 29, 9, 0, 0, tzinfo=timezone.utc))
            reg_a3, _ = await _register_and_finish(
                client, headers, agent_name="dev", task_title="A W53-1", cwd=cwd_a, session_id="a-w53-1"
            )
            reg_a4, _ = await _register_and_finish(
                client, headers, agent_name="dev", task_title="A W53-2", cwd=cwd_a, session_id="a-w53-2"
            )
            assert reg_a3["sprint_id"] == reg_a4["sprint_id"]
            assert reg_a3["sprint_id"] != reg_a1["sprint_id"]

            # Week 52 sprint was never auto-closed; human can still inspect and close it
            w52 = (await client.get(f"/api/v1/sprints/{reg_a1['sprint_id']}")).json()
            w53 = (await client.get(f"/api/v1/sprints/{reg_a3['sprint_id']}")).json()
            assert w52["status"] == "active"
            assert w52["ticket_count"] == 2
            assert w53["status"] == "active"
            assert w53["ticket_count"] == 2
            assert "2026-W52" in w52["name"]
            assert "2026-W53" in w53["name"]

    asyncio.run(scenario())


def test_legacy_auto_sprint_reused_in_same_week(test_db, freeze_utc, tmp_path: Path):
    """Pre-existing legacy 'Auto Sprint — ...' rows (without auto_week metadata) are reused within their week."""
    freeze_utc(datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc))
    cwd = str(tmp_path / "legacy-proj")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            proj = (
                await client.post(
                    "/api/v1/projects/",
                    headers=headers,
                    json={"name": "Legacy Proj", "slug": "legacy-proj"},
                )
            ).json()

            conn = sqlite3.connect(str(test_db["db_path"]))
            cur = conn.execute(
                """INSERT INTO sprints (name, goal, project_id, status, start_date, end_date, metadata, created_at, updated_at)
                   VALUES ('Auto Sprint — Legacy Proj', 'Legacy auto sprint', ?, 'active', '2026-12-28', NULL, '{}', '2026-12-28 08:00:00', '2026-12-28 08:00:00')""",
                (proj["id"],),
            )
            legacy_id = cur.lastrowid
            conn.commit()
            conn.close()

            reg, end = await _register_and_finish(
                client,
                headers,
                agent_name="dev",
                task_title="Task in legacy auto sprint",
                cwd=cwd,
                session_id="legacy-sess-1",
            )
            assert reg["sprint_id"] == legacy_id
            assert end["sprint_completed"] is False
            detail = (await client.get(f"/api/v1/sprints/{legacy_id}")).json()
            assert detail["status"] == "active"
            assert detail["is_auto_sprint"] is True

    asyncio.run(scenario())


def test_old_one_ticket_sprints_listed_for_review_and_never_auto_merged(
    test_db, freeze_utc, tmp_path: Path
):
    """Old one-ticket sprints are listed for a person to review and are never auto-merged or mutated."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))
    headers = test_db["headers"]

    conn = sqlite3.connect(str(test_db["db_path"]))
    cur = conn.execute(
        "INSERT INTO projects (name, slug) VALUES ('Old Work', 'old-work')"
    )
    proj_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO projects (name, slug) VALUES ('Other Proj', 'other-proj')"
    )
    other_proj_id = cur.lastrowid

    # 3 historical completed one-ticket sprints (from the old bug)
    old_completed_ids = []
    for i in range(1, 4):
        c = conn.execute(
            """INSERT INTO sprints (name, project_id, status, start_date, created_at, updated_at)
               VALUES (?, ?, 'completed', '2026-12-10', '2026-12-10 10:00:00', '2026-12-10 11:00:00')""",
            (f"Auto Sprint — Old Work #{i}", proj_id),
        )
        sid = c.lastrowid
        old_completed_ids.append(sid)
        conn.execute(
            """INSERT INTO tickets (title, status, priority, project_id, sprint_id, closed_at)
               VALUES (?, 'done', 'p2', ?, ?, '2026-12-10 11:00:00')""",
            (f"Legacy ticket {i}", proj_id, sid),
        )

    # 1 stale active auto sprint from a previous week (2026-W51) with 1 ticket
    c = conn.execute(
        """INSERT INTO sprints (name, project_id, status, start_date, end_date, metadata, created_at, updated_at)
           VALUES ('Auto Sprint — Old Work (2026-W51)', ?, 'active', '2026-12-16', NULL,
                   '{"auto_created": true, "auto_week": "2026-W51"}', '2026-12-16 09:00:00', '2026-12-16 09:00:00')""",
        (proj_id,),
    )
    stale_auto_id = c.lastrowid
    conn.execute(
        "INSERT INTO tickets (title, status, priority, project_id, sprint_id) VALUES ('Stale weekly task', 'done', 'p2', ?, ?)",
        (proj_id, stale_auto_id),
    )

    # 1 current-week active auto sprint with 1 ticket (should NOT appear by default)
    c = conn.execute(
        """INSERT INTO sprints (name, project_id, status, start_date, end_date, metadata, created_at, updated_at)
           VALUES ('Auto Sprint — Old Work (2026-W53)', ?, 'active', '2026-12-29', NULL,
                   '{"auto_created": true, "auto_week": "2026-W53"}', '2026-12-29 09:00:00', '2026-12-29 09:00:00')""",
        (proj_id,),
    )
    current_auto_id = c.lastrowid
    conn.execute(
        "INSERT INTO tickets (title, status, priority, project_id, sprint_id) VALUES ('Current week task', 'in_progress', 'p2', ?, ?)",
        (proj_id, current_auto_id),
    )

    # 1 completed multi-ticket sprint (3 tickets — must NOT appear)
    c = conn.execute(
        "INSERT INTO sprints (name, project_id, status, start_date) VALUES ('Healthy Sprint', ?, 'completed', '2026-12-01')",
        (proj_id,),
    )
    healthy_id = c.lastrowid
    for j in range(3):
        conn.execute(
            "INSERT INTO tickets (title, status, priority, project_id, sprint_id) VALUES (?, 'done', 'p2', ?, ?)",
            (f"Healthy {j}", proj_id, healthy_id),
        )

    # 1 completed empty sprint (0 tickets — must NOT appear)
    conn.execute(
        "INSERT INTO sprints (name, project_id, status, start_date) VALUES ('Empty Sprint', ?, 'completed', '2026-12-01')",
        (proj_id,),
    )

    # 1 completed one-ticket sprint in another project (tests project_id filter)
    c = conn.execute(
        "INSERT INTO sprints (name, project_id, status, start_date) VALUES ('Auto Sprint — Other', ?, 'completed', '2026-12-05')",
        (other_proj_id,),
    )
    other_one_id = c.lastrowid
    conn.execute(
        "INSERT INTO tickets (title, status, priority, project_id, sprint_id) VALUES ('Other solo', 'done', 'p2', ?, ?)",
        (other_proj_id, other_one_id),
    )

    conn.commit()
    conn.close()

    async def scenario():
        async with make_async_client() as client:
            resp = await client.get(f"/api/v1/sprints/one-ticket?project_id={proj_id}")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["auto_merged"] is False
            assert "never merged automatically" in body["note"].lower()

            returned_ids = {s["id"] for s in body["data"]}
            assert returned_ids == set(old_completed_ids) | {stale_auto_id}
            assert body["total"] == 4

            for item in body["data"]:
                assert item["ticket_count"] == 1
                assert item["ticket_id"] is not None
                assert item["ticket_title"]

            # include_active=true also includes current-week active one-ticket sprint
            resp_all = await client.get(
                f"/api/v1/sprints/one-ticket?project_id={proj_id}&include_active=true"
            )
            assert resp_all.status_code == 200
            all_ids = {s["id"] for s in resp_all.json()["data"]}
            assert current_auto_id in all_ids
            assert len(all_ids) == 5

            # Unfiltered includes other project's old one-ticket sprint too
            resp_global = await client.get("/api/v1/sprints/one-ticket")
            assert other_one_id in {s["id"] for s in resp_global.json()["data"]}

            # Verify nothing was auto-merged or mutated in DB
            conn2 = sqlite3.connect(str(test_db["db_path"]))
            rows = conn2.execute(
                "SELECT id, status FROM sprints WHERE id IN (?, ?, ?)",
                tuple(old_completed_ids),
            ).fetchall()
            conn2.close()
            assert len(rows) == 3
            assert all(r[1] == "completed" for r in rows)

    asyncio.run(scenario())


def test_malformed_end_date_does_not_auto_close_or_crash(test_db, freeze_utc, tmp_path: Path):
    """A sprint with an unparseable end_date fails safe: stays active without crashing."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))
    cwd = str(tmp_path / "bad-date-app")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            proj = (
                await client.post(
                    "/api/v1/projects/",
                    headers=headers,
                    json={"name": "Bad Date App", "slug": "bad-date-app"},
                )
            ).json()
            sp = (
                await client.post(
                    "/api/v1/sprints/",
                    headers=headers,
                    json={
                        "name": "Weird Date Sprint",
                        "project_id": proj["id"],
                        "status": "active",
                        "end_date": "TBD-next-month",
                    },
                )
            ).json()

            _, end = await _register_and_finish(
                client,
                headers,
                agent_name="dev",
                task_title="Safe completion",
                cwd=cwd,
                session_id="bad-date-sess",
            )
            assert end["sprint_completed"] is False
            detail = (await client.get(f"/api/v1/sprints/{sp['id']}")).json()
            assert detail["status"] == "active"
            assert detail["is_past_end_date"] is False

    asyncio.run(scenario())


def test_error_session_does_not_close_ticket_or_expired_sprint(test_db, freeze_utc, tmp_path: Path):
    """A session ending in 'error' leaves its ticket open and never closes even a past-end-date sprint."""
    freeze_utc(datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc))
    cwd = str(tmp_path / "err-app")
    headers = test_db["headers"]

    async def scenario():
        async with make_async_client() as client:
            proj = (
                await client.post(
                    "/api/v1/projects/",
                    headers=headers,
                    json={"name": "Err App", "slug": "err-app"},
                )
            ).json()
            sp = (
                await client.post(
                    "/api/v1/sprints/",
                    headers=headers,
                    json={
                        "name": "Expired Error Sprint",
                        "project_id": proj["id"],
                        "status": "active",
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-20",
                    },
                )
            ).json()

            reg = (
                await client.post(
                    "/api/v1/tracking/auto-register",
                    headers=headers,
                    json={
                        "agent_name": "dev",
                        "task_title": "Failing task",
                        "cwd": cwd,
                        "session_id": "err-sess-1",
                    },
                )
            ).json()

            end = (
                await client.post(
                    "/api/v1/tracking/sessions/err-sess-1/end",
                    headers=headers,
                    json={"status": "error", "summary": "Crashed"},
                )
            ).json()
            assert end["sprint_completed"] is False

            detail = (await client.get(f"/api/v1/sprints/{sp['id']}")).json()
            assert detail["status"] == "active"
            assert detail["open_ticket_count"] == 1
            assert detail["done_ticket_count"] == 0
            assert detail["all_current_tickets_done"] is False
            assert reg["sprint_id"] == sp["id"]

    asyncio.run(scenario())
