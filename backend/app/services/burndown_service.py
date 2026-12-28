"""
Agent Board — Sprint burndown & daily snapshot service.

Centralizes:
  - Taking per-sprint ticket-status snapshots (including ``cancelled`` in its
    own column and excluding cancelled/done tickets from ``remaining``).
  - Automated daily snapshot collection for active sprints via a background
    lifespan task.
  - Burndown series calculation with explicit ``None`` gap markers for missing
    days so charts show gaps as gaps rather than interpolating across them.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping

import aiosqlite

from app.database import get_db_ctx

logger = logging.getLogger("agent_board.burndown")

DEFAULT_SNAPSHOT_CHECK_INTERVAL_SECONDS = 3600  # Check hourly; records at most one auto snapshot per UTC day


def _utc_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_iso_date(value: str | None) -> date | None:
    """Parse ``YYYY-MM-DD`` (or an ISO timestamp prefix) into a ``date``."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def compute_remaining(counts: Mapping[str, Any]) -> int:
    """Return remaining work count (open tickets, excluding done and cancelled)."""
    return (
        int(counts.get("todo") or 0)
        + int(counts.get("in_progress") or 0)
        + int(counts.get("review") or 0)
        + int(counts.get("blocked") or 0)
    )


def compute_non_cancelled_total(counts: Mapping[str, Any]) -> int:
    """Return actionable sprint scope (all tickets except cancelled)."""
    return compute_remaining(counts) + int(counts.get("done") or 0)


def is_daily_snapshot_enabled() -> bool:
    raw = os.getenv("BURNDOWN_SNAPSHOT_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def get_snapshot_check_interval() -> float:
    raw = os.getenv("BURNDOWN_SNAPSHOT_CHECK_INTERVAL_SECONDS", "").strip()
    if not raw:
        return float(DEFAULT_SNAPSHOT_CHECK_INTERVAL_SECONDS)
    try:
        value = float(raw)
        if value <= 0:
            raise ValueError("interval must be positive")
        return value
    except ValueError:
        logger.warning(
            "Invalid BURNDOWN_SNAPSHOT_CHECK_INTERVAL_SECONDS=%r; falling back to %ds",
            raw,
            DEFAULT_SNAPSHOT_CHECK_INTERVAL_SECONDS,
        )
        return float(DEFAULT_SNAPSHOT_CHECK_INTERVAL_SECONDS)


async def take_sprint_snapshot(
    db: aiosqlite.Connection,
    sprint_id: int,
    *,
    snapshot_date: str | None = None,
    now: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Capture and upsert a status snapshot for *sprint_id* on *snapshot_date*."""
    day = snapshot_date or _utc_today_str()
    timestamp = now or _utc_now_str()

    cursor = await db.execute(
        "SELECT status, COUNT(*) AS cnt FROM tickets WHERE sprint_id = ? GROUP BY status",
        (sprint_id,),
    )
    counts = {row["status"]: int(row["cnt"]) for row in await cursor.fetchall()}

    todo = counts.get("todo", 0)
    in_progress = counts.get("in_progress", 0)
    review = counts.get("review", 0)
    done = counts.get("done", 0)
    blocked = counts.get("blocked", 0)
    cancelled = counts.get("cancelled", 0)
    total = sum(counts.values())
    remaining = compute_remaining(counts)

    await db.execute(
        """
        INSERT OR REPLACE INTO sprint_snapshots
            (sprint_id, date, todo, in_progress, review, done, blocked, cancelled, total, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (sprint_id, day, todo, in_progress, review, done, blocked, cancelled, total, timestamp),
    )
    if commit:
        await db.commit()

    return {
        "ok": True,
        "sprint_id": sprint_id,
        "date": day,
        "todo": todo,
        "in_progress": in_progress,
        "review": review,
        "done": done,
        "blocked": blocked,
        "cancelled": cancelled,
        "total": total,
        "remaining": remaining,
        "counts": counts,
    }


async def take_daily_snapshots(
    db: aiosqlite.Connection,
    *,
    snapshot_date: str | None = None,
    only_if_missing: bool = True,
) -> dict[str, Any]:
    """Take daily burndown snapshots for all currently active sprints.

    When ``only_if_missing`` is True (default for the background scheduler),
    sprints that already have a snapshot for ``snapshot_date`` are skipped so
    the scheduler records at most one automatic snapshot per sprint per UTC day.
    """
    day = snapshot_date or _utc_today_str()
    now = _utc_now_str()

    cursor = await db.execute("SELECT id FROM sprints WHERE status = 'active' ORDER BY id")
    active_ids = [int(row["id"]) for row in await cursor.fetchall()]

    taken_ids: list[int] = []
    skipped = 0

    for sprint_id in active_ids:
        if only_if_missing:
            exists_cursor = await db.execute(
                "SELECT 1 FROM sprint_snapshots WHERE sprint_id = ? AND date = ? LIMIT 1",
                (sprint_id, day),
            )
            if await exists_cursor.fetchone() is not None:
                skipped += 1
                continue

        await take_sprint_snapshot(
            db,
            sprint_id,
            snapshot_date=day,
            now=now,
            commit=False,
        )
        taken_ids.append(sprint_id)

    if taken_ids:
        await db.commit()

    return {
        "date": day,
        "active_sprints": len(active_ids),
        "taken": len(taken_ids),
        "skipped": skipped,
        "sprint_ids": taken_ids,
    }


async def run_daily_snapshot_loop(
    stop_event: asyncio.Event,
    *,
    interval_seconds: float | None = None,
) -> None:
    """Periodically ensure every active sprint has a daily burndown snapshot."""
    interval = interval_seconds if interval_seconds is not None else get_snapshot_check_interval()
    logger.info("Burndown daily snapshot background task started (check interval=%ss)", interval)

    while not stop_event.is_set():
        try:
            async with get_db_ctx() as db:
                result = await take_daily_snapshots(db, only_if_missing=True)
            if result["taken"] > 0:
                logger.info(
                    "Recorded daily burndown snapshots for %d active sprint(s) on %s (ids=%s)",
                    result["taken"],
                    result["date"],
                    result["sprint_ids"],
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to record daily burndown snapshots")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue

    logger.info("Burndown daily snapshot background task stopped.")


async def build_burndown(db: aiosqlite.Connection, sprint_id: int) -> dict[str, Any] | None:
    """Build ideal and actual burndown series for *sprint_id*.

    - ``remaining`` excludes both ``done`` and ``cancelled`` tickets.
    - ``ideal`` starts from the first snapshot's non-cancelled ticket count.
    - Missing calendar days between the first and last snapshot appear in
      ``actual`` with ``remaining: None`` and ``missing: True`` so consumers
      and charts render gaps as breaks rather than straight connecting lines.
    """
    cursor = await db.execute(
        "SELECT id, start_date, end_date FROM sprints WHERE id = ?",
        (sprint_id,),
    )
    sprint = await cursor.fetchone()
    if sprint is None:
        return None

    cursor = await db.execute(
        """
        SELECT date, todo, in_progress, review, done, blocked, cancelled, total
        FROM sprint_snapshots
        WHERE sprint_id = ?
        ORDER BY date ASC
        """,
        (sprint_id,),
    )
    snapshots = [dict(row) for row in await cursor.fetchall()]

    # Ideal burndown line (non-cancelled scope from first snapshot down to 0)
    ideal: list[dict[str, Any]] = []
    start_dt = _parse_iso_date(sprint["start_date"])
    end_dt = _parse_iso_date(sprint["end_date"])
    if start_dt and end_dt and end_dt >= start_dt and snapshots:
        total_days = (end_dt - start_dt).days
        initial_scope = compute_non_cancelled_total(snapshots[0])
        if total_days > 0:
            for i in range(total_days + 1):
                day = start_dt + timedelta(days=i)
                remaining = initial_scope - (initial_scope * i / total_days)
                ideal.append({"date": day.isoformat(), "remaining": round(remaining, 1)})
        else:
            ideal.append({"date": start_dt.isoformat(), "remaining": round(float(initial_scope), 1)})

    # Actual burndown series with explicit gap entries for missing days
    actual: list[dict[str, Any]] = []
    gap_dates: list[str] = []

    if snapshots:
        parsed_by_date: dict[date, dict[str, Any]] = {}
        unparseable: list[dict[str, Any]] = []
        for s in snapshots:
            d = _parse_iso_date(s["date"])
            if d is None:
                unparseable.append(s)
            else:
                parsed_by_date[d] = s

        if parsed_by_date:
            first_day = min(parsed_by_date)
            last_day = max(parsed_by_date)
            cur = first_day
            while cur <= last_day:
                day_str = cur.isoformat()
                snap = parsed_by_date.get(cur)
                if snap is not None:
                    actual.append(
                        {
                            "date": day_str,
                            "remaining": compute_remaining(snap),
                            "todo": int(snap["todo"]),
                            "in_progress": int(snap["in_progress"]),
                            "review": int(snap["review"]),
                            "done": int(snap["done"]),
                            "blocked": int(snap["blocked"]),
                            "cancelled": int(snap["cancelled"]),
                            "total": int(snap["total"]),
                            "missing": False,
                        }
                    )
                else:
                    gap_dates.append(day_str)
                    actual.append(
                        {
                            "date": day_str,
                            "remaining": None,
                            "todo": None,
                            "in_progress": None,
                            "review": None,
                            "done": None,
                            "blocked": None,
                            "cancelled": None,
                            "total": None,
                            "missing": True,
                        }
                    )
                cur += timedelta(days=1)

        for s in unparseable:
            actual.append(
                {
                    "date": s["date"],
                    "remaining": compute_remaining(s),
                    "todo": int(s["todo"]),
                    "in_progress": int(s["in_progress"]),
                    "review": int(s["review"]),
                    "done": int(s["done"]),
                    "blocked": int(s["blocked"]),
                    "cancelled": int(s["cancelled"]),
                    "total": int(s["total"]),
                    "missing": False,
                }
            )

    return {
        "sprint_id": sprint_id,
        "start_date": sprint["start_date"],
        "end_date": sprint["end_date"],
        "ideal": ideal,
        "actual": actual,
        "has_gaps": len(gap_dates) > 0,
        "gap_dates": gap_dates,
    }
