# Ticket lifecycle

Source of truth: `_TRANSITIONS` in `backend/app/routes/tickets.py`.
Tests: `backend/tests/test_ticket_lifecycle.py` checks every lifecycle endpoint against every reachable state.

```mermaid
stateDiagram-v2
    [*] --> todo
    todo --> in_progress : POST /start
    todo --> cancelled
    in_progress --> review : POST /review
    in_progress --> done : POST /done
    in_progress --> blocked : POST /block
    in_progress --> todo
    in_progress --> cancelled
    blocked --> in_progress : POST /unblock
    blocked --> cancelled
    review --> done : POST /done
    review --> in_progress : POST /start
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

## Rules

- **Illegal transitions** return `422` with the allowed targets, e.g.
  `Cannot transition from 'todo' to 'done'`. The ticket is left unchanged.
- **Terminal states** (`done`, `cancelled`) have no outgoing transitions.
- **`todo → done` is not allowed.** A ticket has to pass through `in_progress`, so an agent can't close work it never started.
- **`/done`** stamps `closed_at` with the server's UTC time (SQLite `datetime('now')`). It also accepts an optional `close_summary` query parameter.
- **`/block`** requires `{"reason": ...}` and inserts an active row in `blockers`. **`/unblock`** resolves all active blockers for the ticket.
- Every lifecycle transition writes an `activity_log` row (`ticket.<status>`, old → new) as an audit trail.
- No endpoint currently moves a ticket to `cancelled` or back to `todo`. Those edges exist only in the table, so reaching those states needs the override paths below.

## Override paths (not validated)

`PUT /api/v1/tickets/{id}` with `status` and `POST /api/v1/tickets/bulk/status` only check that the status is a known value. They **skip** the state machine and don't set `closed_at` or write the lifecycle audit event. These are admin and kanban drag-and-drop overrides. Agents should use the lifecycle endpoints.

## Running the tests

```bash
cd backend
python3 -m venv venv && ./venv/bin/pip install -r requirements-dev.txt
./venv/bin/python -m pytest
```

Every test builds a fresh SQLite database in a temp directory, so the dev database is never touched.
