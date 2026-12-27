from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import aiosqlite

from app.routes.tracking import AutoRegisterRequest, auto_register


class SprintAssignmentTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await aiosqlite.connect(":memory:")
        self.addAsyncCleanup(self.db.close)
        self.db.row_factory = aiosqlite.Row
        schema = Path(__file__).resolve().parents[1] / "src/db/schema.sql"
        await self.db.executescript(schema.read_text())
        await self.db.execute(
            "INSERT INTO projects (name, slug) VALUES ('Demo', 'demo'), ('Other', 'other')"
        )
        await self.db.execute(
            """INSERT INTO sprints (name, project_id, status) VALUES
               ('Sprint 10', 1, 'active'), ('Sprint 12', 1, 'planning'),
               ('Sprint 1', 2, 'active'), ('Sprint 2', 2, 'planning')"""
        )

    async def register(self, prompt):
        body = AutoRegisterRequest(agent_name="tester", cwd="/demo",
                                   task_description=prompt, session_id=prompt)
        with patch("app.routes.tracking.broadcast", new_callable=AsyncMock):
            result = await auto_register(body, db=self.db)
        async with self.db.execute(
            "SELECT sprint_id, description FROM tickets WHERE id = ?", (result["ticket_id"],)
        ) as cursor:
            return await cursor.fetchone()

    async def test_whole_number_and_case(self):
        target = await self.db.execute(
            "INSERT INTO sprints (name, project_id) VALUES ('Sprint 1 — API', 1)"
        )
        for label in ("Sprint 1", "sprint 1", "SPRINT 1", "Sprint-1", "SPRINT_1", "Sprint1"):
            with self.subTest(label=label):
                ticket = await self.register(f"{label}, Task T3")
                self.assertEqual(ticket["sprint_id"], target.lastrowid)

    async def test_newest_matching_name_wins(self):
        await self.db.execute(
            "INSERT INTO sprints (name, project_id) VALUES ('Sprint 3', 1)"
        )
        target = await self.db.execute(
            "INSERT INTO sprints (name, project_id) VALUES ('Release SPRINT_3', 1)"
        )
        await self.db.execute(
            "INSERT INTO sprints (name, project_id) VALUES ('Sprint 30', 1)"
        )
        ticket = await self.register("Sprint 3, Task T3")
        self.assertEqual(ticket["sprint_id"], target.lastrowid)

    async def test_missing_reference_does_not_fall_back_or_cross_projects(self):
        for number in (1, 2):
            ticket = await self.register(f"sprint {number}, Task T3")
            self.assertIsNone(ticket["sprint_id"])
            self.assertIn(f"Sprint {number} not found", ticket["description"])

    async def test_no_reference_uses_active_sprint(self):
        ticket = await self.register("Build the endpoint")
        self.assertEqual(ticket["sprint_id"], 1)
