"""
Agent Board — keep one blocker per failing CI check, and clear it on success.

github_check_results holds the latest result of each check run per check suite.
Its blocker_id means "this result still holds that blocker", so a blocker can be
resolved as soon as no result holds it. Blockers made by people are never touched.

The functions here don't commit; the caller owns the transaction.
"""

from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

FAILED = frozenset({"failure", "timed_out"})
PASSED = frozenset({"success"})


@dataclass(frozen=True)
class CheckOutcome:
    stale: bool = False
    opened: bool = False
    resolved: int = 0


async def record_check(
    db: aiosqlite.Connection,
    *,
    ticket_id: int,
    repo: str,
    name: str,
    suite_id: str,
    head_sha: str,
    started_at: str,
    conclusion: str,
    reason: str,
) -> CheckOutcome:
    """Store a passed or failed check and open, update or resolve its blocker."""
    cursor = await db.execute(
        """
        SELECT r.suite_id, r.head_sha, r.started_at, b.id AS blocker_id
        FROM github_check_results r
        LEFT JOIN blockers b ON b.id = r.blocker_id AND b.status = 'active'
        WHERE r.ticket_id = ? AND r.repo = ? AND r.check_name = ?
        """,
        (ticket_id, repo, name),
    )
    rows = await cursor.fetchall()

    # Two workflows can have a job with the same name. On one commit they are
    # different checks, told apart by suite. A result for another commit, or a
    # re-run in the same suite, replaces the earlier one.
    replaced = [r for r in rows if r["suite_id"] == suite_id or r["head_sha"] != head_sha]

    # GitHub doesn't deliver events in order. Timestamps are ISO 8601 in UTC.
    if started_at and any(r["started_at"] > started_at for r in replaced):
        return CheckOutcome(stale=True)

    held = {r["blocker_id"] for r in rows if r["blocker_id"] is not None}
    still_held = {
        r["blocker_id"] for r in rows if r["blocker_id"] is not None and r not in replaced
    }

    blocker_id = None
    opened = False
    if conclusion in FAILED:
        if held:
            blocker_id = max(held)
            await db.execute(
                "UPDATE blockers SET reason = ? WHERE id = ?", (reason, blocker_id)
            )
        else:
            cursor = await db.execute(
                "INSERT INTO blockers (ticket_id, reason) VALUES (?, ?)", (ticket_id, reason)
            )
            blocker_id = cursor.lastrowid
            opened = True
        still_held.add(blocker_id)

    for row in replaced:
        await db.execute(
            """
            UPDATE github_check_results SET blocker_id = NULL
            WHERE ticket_id = ? AND repo = ? AND check_name = ? AND suite_id = ?
            """,
            (ticket_id, repo, name, row["suite_id"]),
        )
    await db.execute(
        """
        INSERT OR REPLACE INTO github_check_results
            (ticket_id, repo, check_name, suite_id, head_sha, started_at, conclusion, blocker_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (ticket_id, repo, name, suite_id, head_sha, started_at, conclusion, blocker_id),
    )

    released = held - still_held
    for released_id in released:
        await db.execute(
            "UPDATE blockers SET status = 'resolved', resolved_at = datetime('now') WHERE id = ?",
            (released_id,),
        )
    return CheckOutcome(opened=opened, resolved=len(released))


async def has_failing_check(db: aiosqlite.Connection, ticket_id: int) -> bool:
    """True while any CI check still holds an active blocker on the ticket."""
    cursor = await db.execute(
        """
        SELECT 1 FROM github_check_results r
        JOIN blockers b ON b.id = r.blocker_id AND b.status = 'active'
        WHERE r.ticket_id = ? LIMIT 1
        """,
        (ticket_id,),
    )
    return await cursor.fetchone() is not None
