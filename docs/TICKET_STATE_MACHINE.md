# Ticket state machine

The source of truth is `_TRANSITIONS` in `backend/app/routes/tickets.py`.
`backend/tests/test_ticket_lifecycle.py` checks every (state, action) pair against that table.

```mermaid
stateDiagram-v2
    [*] --> todo
    todo --> in_progress: POST /start
    todo --> cancelled
    in_progress --> review: POST /review
    in_progress --> done: POST /done
    in_progress --> blocked: POST /block
    in_progress --> todo
    in_progress --> cancelled
    blocked --> in_progress: POST /unblock
    blocked --> cancelled
    review --> done: POST /done
    review --> in_progress: POST /start
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

## Rules enforced by the lifecycle endpoints (`/api/v1/tickets/{id}/...`)

| Rule | Behaviour |
|------|-----------|
| Illegal transition (e.g. `todo` → `done`) | `422`, ticket unchanged |
| `done` and `cancelled` are terminal | every lifecycle action returns `422` |
| `/unblock` on a ticket that is not `blocked` | `422`; blocker records are not touched |
| `/done` | sets `closed_at` to the server's UTC time (`YYYY-MM-DD HH:MM:SS`) |
| Each accepted transition | writes an `activity_log` row (`ticket.<status>`, old → new) |

## Known bypasses (deliberate)

`PUT /tickets/{id}` and `POST /tickets/bulk/status` set `status` directly, without validating the transition.
The board UI's drag-and-drop and bulk actions depend on this admin override.
Agents should use the lifecycle endpoints so their state changes are validated and audited.

## Running the tests

```bash
cd backend
python3 -m venv .venv-test && .venv-test/bin/pip install -r requirements-dev.txt
.venv-test/bin/pytest
```

Each test runs against a fresh temporary SQLite database. The dev DB is never touched.
