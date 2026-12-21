# Ticket State Machine

The single source of truth is `_TRANSITIONS` in `backend/app/routes/tickets.py`.
**Every** write path enforces it: the lifecycle endpoints (`/start`, `/block`,
`/unblock`, `/review`, `/done`), `PUT /tickets/{id}`, and `POST /tickets/bulk/status`.

```mermaid
stateDiagram-v2
    [*] --> todo
    todo --> in_progress : start
    todo --> cancelled
    in_progress --> review : review
    in_progress --> done : done
    in_progress --> blocked : block
    in_progress --> todo
    in_progress --> cancelled
    blocked --> in_progress : unblock
    blocked --> cancelled
    review --> done : done
    review --> in_progress : changes requested
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

## Rules

- `done` and `cancelled` are **terminal**. A finished ticket can't be reopened via any endpoint.
- An illegal move returns **422**, and the ticket stays unchanged.
- Setting a ticket to its current status through `PUT` or bulk status is a no-op, not an error.
- `POST /bulk/status` is **all-or-nothing**. If any ID is unknown, the batch returns 404. If any ticket would make an illegal move, it returns 422 and lists the offending IDs. In both cases no ticket is updated.
- Entering `done` by any path sets `closed_at` to the current UTC timestamp.
- Tickets can be *created* in any status. That allows imports, such as sprint-file ingestion.

## Tests

```bash
cd backend && python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

`tests/test_ticket_state_machine.py` checks every (source, target) pair against
the table, so changing `_TRANSITIONS` changes the expected results automatically.
