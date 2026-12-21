# Ticket lifecycle (status state machine)

The single source of truth is `backend/app/services/ticket_state.py`. Every
code path that changes `tickets.status` goes through it:
`POST /tickets/{id}/{start,block,unblock,review,done}`, `PUT /tickets/{id}`,
and `POST /tickets/bulk/status`.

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
    review --> in_progress
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

## Rules

- `done` and `cancelled` are terminal. A ticket cannot be reopened through any endpoint.
- A ticket cannot jump from `todo` to `done`/`review`; it must be started first.
- A blocked ticket must be unblocked before it can be reviewed or completed.
- An illegal transition returns **422** with the allowed targets in `detail`.
- `PUT` with the ticket's current status is a no-op and is allowed, so other field edits still work.
  A lifecycle endpoint called on a ticket already in its target state, such as `/done` twice, returns 422.
- `bulk/status` is **all-or-nothing**. If any ID is missing or would make an illegal move, nothing
  is written and `detail` lists every offending `#id`. Duplicate IDs are collapsed.
- Entering `done` always sets `closed_at` to a real timestamp.

Other writers: GitHub PR-merge sync (`routes/github.py`) and session end (`routes/tracking.py`)
set `done` directly with their own SQL. They are not yet routed through the state machine.

## Tests

```bash
cd backend
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

Tests run against a throwaway SQLite DB (set through `DB_PATH` in `tests/conftest.py`), never `data/agent-board.db`.
