import unittest

import aiosqlite

from app.database import _SCHEMA_PATH
from app.routes.sprints import complete_sprint, velocity_summary


class SprintVelocityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await aiosqlite.connect(":memory:")
        self.addAsyncCleanup(self.db.close)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await self.db.executescript(_SCHEMA_PATH.read_text())
        await self.db.executescript("""
            INSERT INTO projects (name, slug) VALUES ('Alpha', 'alpha'), ('Beta', 'beta');
            INSERT INTO sprints (name, project_id, status) VALUES
                ('Current', 1, 'active'), ('Next', 1, 'planning'),
                ('Dropped', 1, 'cancelled'), ('Legacy', 2, 'completed');
            INSERT INTO tickets (title, project_id, sprint_id, status) VALUES
                ('Historical', 2, 4, 'done');
        """)

    async def summary(self, project_id=1):
        return (await velocity_summary(project_id, self.db))["sprints"]

    def assert_metrics(self, row, expected):
        keys = ("total_tickets", "done_tickets", "total_points", "done_points")
        self.assertEqual(tuple(row[key] for key in keys), expected)

    async def test_only_completed_and_no_backfill_on_restart(self):
        await self.db.executescript(_SCHEMA_PATH.read_text())
        self.assertEqual(await self.summary(), [])
        legacy, = await self.summary(None)
        self.assertEqual(legacy["velocity_status"], "not_recorded")
        self.assert_metrics(legacy, (None,) * 4)

    async def test_empty_sprint_records_zero(self):
        await complete_sprint(1, self.db)
        row, = await self.summary()
        self.assertEqual(row["velocity_status"], "recorded")
        self.assert_metrics(row, (0, 0, 0, 0))

    async def test_manual_completion_freezes_points_and_scope(self):
        await self.db.executescript("""
            INSERT INTO tickets (title, project_id, sprint_id, status) VALUES
                ('First', 1, 1, 'done'), ('Second', 1, 1, 'done');
        """)
        await complete_sprint(1, self.db)
        await self.db.execute("UPDATE tickets SET priority = 'p0' WHERE sprint_id = 1")
        self.assert_metrics((await self.summary())[0], (2, 2, 4, 4))
        await self.db.execute("DELETE FROM tickets WHERE sprint_id = 1")
        self.assert_metrics((await self.summary())[0], (2, 2, 4, 4))

    async def test_status_update_is_atomic_and_late_work_does_not_count(self):
        await self.db.executescript("""
            INSERT INTO tickets (title, project_id, sprint_id, status, priority) VALUES
                ('Early', 1, 1, 'done', 'p1'), ('Late', 1, 1, 'todo', 'p3');
        """)
        close = "UPDATE sprints SET status = 'completed' WHERE id = 1 AND status = 'active'"
        await self.db.execute(close)
        await self.db.rollback()
        self.assertEqual(await self.summary(), [])
        await self.db.execute(close)
        await self.db.execute("UPDATE tickets SET status = 'done' WHERE sprint_id = 1")
        self.assert_metrics((await self.summary())[0], (2, 1, 4, 3))
