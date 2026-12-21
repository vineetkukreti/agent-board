# Ticket lifecycle (state machine)

Source of truth: `_TRANSITIONS` in `backend/app/routes/tickets.py`.
Tests: `backend/tests/test_ticket_lifecycle.py`. They check every (state, action) pair against that table.

```mermaid
stateDiagram-v2
    [*] --> todo
    todo --> in_progress : POST /start
    in_progress --> review : POST /review
    in_progress --> done : POST /done
    in_progress --> blocked : POST /block
    in_progress --> todo
    blocked --> in_progress : POST /unblock
    review --> done : POST /done
    review --> in_progress : POST /start
    todo --> cancelled
    in_progress --> cancelled
    blocked --> cancelled
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

| Endpoint | Target | Notes |
|----------|--------|-------|
| `POST /tickets/{id}/start` | `in_progress` | Allowed from `todo` and `review`. |
| `POST /tickets/{id}/block` | `blocked` | Also inserts a `blockers` row (`reason`, optional blocking ticket/agent). |
| `POST /tickets/{id}/unblock` | `in_progress` | Only from `blocked`. Resolves every active blocker. |
| `POST /tickets/{id}/review` | `review` | Only from `in_progress`. |
| `POST /tickets/{id}/done?close_summary=` | `done` | Sets `closed_at` to a server timestamp. |

Rules:

- `done` and `cancelled` are terminal. Nothing can leave them.
- `todo → done` is rejected, so a ticket can't be closed without being started first.
- A rejected transition returns **422** and changes nothing. An unknown ticket returns **404**.
- Each accepted transition writes an `activity_log` row (`event_type = ticket.<status>`, with `old_value`/`new_value`).

## Known bypasses

`PUT /tickets/{id}` (with a `status` field) and `POST /tickets/bulk/status` only check that the status *value* is valid.
They do **not** enforce the transition table, and they don't set `closed_at`. Treat them as admin overrides, for example for kanban drag-and-drop.
Agents should use the lifecycle endpoints.

## Running the tests

```bash
cd backend
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

Tests use a throwaway SQLite file and override auth, so they need no running server and no network.
