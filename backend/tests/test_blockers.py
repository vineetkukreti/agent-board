"""Run from backend with python -m unittest discover -s tests."""

from pathlib import Path
from unittest import IsolatedAsyncioTestCase

import aiosqlite
from fastapi import HTTPException

from app.routes.tickets import BlockBody, BlockerCreate, add_blocker, block_ticket


class BlockerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await aiosqlite.connect(":memory:")
        self.addAsyncCleanup(self.db.close)
        self.db.row_factory = aiosqlite.Row
        schema = Path(__file__).resolve().parents[1] / "src/db/schema.sql"
        await self.db.executescript(schema.read_text())
        await self.db.executescript("""
            PRAGMA foreign_keys = ON;
            INSERT INTO projects (name, slug) VALUES ('Test', 'test');
            INSERT INTO agents (name, display_name) VALUES ('test', 'Test');
            INSERT INTO tickets (title, project_id, status) VALUES
                ('A', 1, 'in_progress'), ('B', 1, 'in_progress'),
                ('C', 1, 'in_progress'), ('D', 1, 'todo');
        """)

    async def rows(self, sql):
        return [tuple(row) for row in await self.db.execute_fetchall(sql)]

    async def snapshot(self):
        return [await self.rows(f"SELECT * FROM {table} ORDER BY id")
                for table in ("tickets", "blockers", "activity_log")]

    async def rejected(self, route, ticket, body, status, message):
        before = await self.snapshot()
        with self.assertRaises(HTTPException) as error:
            await route(ticket, body, self.db)
        self.assertEqual(error.exception.status_code, status)
        self.assertIn(message, error.exception.detail)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(await self.snapshot(), before)

    async def test_invalid_references_on_both_routes(self):
        for route, model in [(block_ticket, BlockBody), (add_blocker, BlockerCreate)]:
            for ticket, dependency, agent, status, message in [
                (99, None, None, 404, "Ticket not found"),
                (1, 99, None, 404, "Blocking ticket"),
                (1, 2, 99, 404, "Blocking agent"),
                (1, 1, None, 422, "itself"),
            ]:
                with self.subTest(route=route.__name__, message=message):
                    body = model(reason="waiting", blocked_by_ticket_id=dependency,
                                 blocked_by_agent_id=agent)
                    await self.rejected(route, ticket, body, status, message)

    async def test_active_cycles_and_resolved_history(self):
        first = await add_blocker(1, BlockerCreate(reason="B", blocked_by_ticket_id=2), self.db)
        reverse = BlockBody(reason="A", blocked_by_ticket_id=1)
        await self.rejected(block_ticket, 2, reverse, 422, "cycle")
        await block_ticket(2, BlockBody(reason="C", blocked_by_ticket_id=3), self.db)
        await self.rejected(add_blocker, 3, BlockerCreate(**reverse.model_dump()), 422, "cycle")
        await self.db.execute("UPDATE blockers SET status='resolved' WHERE id=?", (first["id"],))
        await self.db.commit()
        result = await block_ticket(3, reverse, self.db)
        self.assertEqual(result["status"], "blocked")

    async def test_success_commits_all_writes(self):
        body = BlockBody(reason="waiting", blocked_by_ticket_id=2, blocked_by_agent_id=1)
        await block_ticket(1, body, self.db)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(await self.rows("SELECT status FROM tickets WHERE id=1"), [("blocked",)])
        self.assertEqual(await self.rows(
            "SELECT ticket_id, blocked_by_ticket_id, blocked_by_agent_id, reason, status FROM blockers"
        ), [(1, 2, 1, "waiting", "active")])
        self.assertEqual(await self.rows("SELECT event_type, entity_id FROM activity_log"),
                         [("ticket.blocked", 1)])

    async def test_rejected_transition_leaves_no_blocker(self):
        await self.rejected(block_ticket, 4, BlockBody(reason="waiting"), 422, "Cannot transition")

    async def test_database_failure_rolls_back_every_write(self):
        for table in ("blockers", "activity_log"):
            with self.subTest(table=table):
                await self.db.execute(f"""
                    CREATE TRIGGER fail BEFORE INSERT ON {table}
                    BEGIN SELECT RAISE(ABORT, 'forced failure'); END
                """)
                before = await self.snapshot()
                with self.assertRaisesRegex(aiosqlite.IntegrityError, "forced failure"):
                    await block_ticket(1, BlockBody(reason="waiting"), self.db)
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(await self.snapshot(), before)
                await self.db.execute("DROP TRIGGER fail")
