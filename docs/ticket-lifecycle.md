# Ticket Lifecycle (State Machine)

The transition table lives in `_TRANSITIONS` in `backend/app/routes/tickets.py`
and the lifecycle endpoints enforce it. Tests: `backend/tests/test_ticket_state_machine.py`.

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

## Rules

- `done` and `cancelled` are terminal. No lifecycle endpoint can leave them.
- An illegal transition returns **422** and leaves the ticket unchanged.
- `POST /done` is allowed only from `in_progress` or `review`. A `todo` ticket
  cannot be closed without first being started.
- `POST /done` sets `closed_at` to the server's UTC time and accepts an
  optional `close_summary` query parameter.
- `POST /block` creates a blocker record. `POST /unblock` works only on a `blocked`
  ticket and resolves all of its active blockers.

## Admin overrides (not enforced by the state machine)

`PUT /tickets/{id}` and `POST /tickets/bulk/status` check only that the status
value is valid. They do **not** check transitions. The Kanban board uses them
for drag-and-drop and for reopening tickets. Automated agents should use the
lifecycle endpoints instead.

## Running the tests

```bash
cd backend
pip install -r requirements-dev.txt
pytest
```
