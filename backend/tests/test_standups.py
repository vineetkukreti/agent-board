import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database
from app.routes.standups import StandupCreate, submit_standup


class StandupSubmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.object(database, "DB_PATH", str(Path(directory) / "test.db"))
        )
        await database.init_db()
        async with database.get_db_ctx() as db:
            await db.execute(
                "INSERT INTO agents (id, name, display_name) VALUES (1, 'test', 'Test')"
            )
            project = await db.execute(
                "INSERT INTO projects (name, slug) VALUES ('Fixture Project', 'fixture-project')"
            )
            self.project_id = project.lastrowid
            await db.commit()

    async def submit(self, today, project_id=None, entry_date="2026-01-02"):
        body = StandupCreate(agent_id=1, project_id=project_id, date=entry_date, today=today)
        async with database.get_db_ctx() as db:
            return await submit_standup(body, db=db, _current=None)

    async def test_retry_updates_same_entry_and_audits_both_submissions(self):
        original = await self.submit("Initial")
        updated = await self.submit("Revised")
        self.assertEqual(updated["id"], original["id"])
        self.assertEqual(updated["created_at"], original["created_at"])

        async with database.get_db_ctx() as db:
            cursor = await db.execute("SELECT today FROM standup_entries")
            self.assertEqual([row["today"] for row in await cursor.fetchall()], ["Revised"])
            cursor = await db.execute(
                "SELECT entity_id FROM activity_log WHERE event_type = 'standup.submitted'"
            )
            self.assertEqual(
                [row["entity_id"] for row in await cursor.fetchall()],
                [original["id"], original["id"]],
            )

    async def test_concurrent_submissions_share_one_entry(self):
        first, second = await asyncio.gather(self.submit("First"), self.submit("Second"))
        self.assertEqual(first["id"], second["id"])

    async def test_different_projects_and_dates_have_separate_entries(self):
        general = await self.submit("General")
        project = await self.submit("Project", project_id=self.project_id)
        next_day = await self.submit("Tomorrow", entry_date="2026-01-03")
        updated_project = await self.submit("Revised project", project_id=self.project_id)
        self.assertEqual(len({general["id"], project["id"], next_day["id"]}), 3)
        self.assertEqual(updated_project["id"], project["id"])

    async def test_legacy_duplicates_are_preserved_and_latest_row_is_updated(self):
        async with database.get_db_ctx() as db:
            await db.executemany(
                "INSERT INTO standup_entries (agent_id, date, today) VALUES (1, ?, ?)",
                [("2026-01-02", "Older"), ("2026-01-02", "Newer")],
            )
            await db.commit()

        await self.submit("Revised")

        async with database.get_db_ctx() as db:
            cursor = await db.execute("SELECT today FROM standup_entries ORDER BY id")
            self.assertEqual(
                [row["today"] for row in await cursor.fetchall()], ["Older", "Revised"]
            )
