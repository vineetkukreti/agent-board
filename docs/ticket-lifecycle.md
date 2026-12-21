# Ticket lifecycle

Ticket status transitions are enforced by `_TRANSITIONS` in
`backend/app/routes/tickets.py` and covered by
`backend/tests/test_ticket_state_machine.py`.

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
    blocked --> in_progress : POST /unblock (resolves active blockers)
    blocked --> cancelled
    review --> done : POST /done
    review --> in_progress : POST /start
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

Rules:
- An illegal transition returns `422`, and the ticket keeps its status.
- `done` and `cancelled` are terminal states. A ticket can't reach `done` straight from `todo`.
- Entering `done` or `cancelled` sets `closed_at` to the server timestamp.

Known gap: `PUT /tickets/{id}` and `POST /tickets/bulk/status` write `status`
directly and **do not** go through the state machine. Use the action endpoints
above when the lifecycle matters.

## Running the backend tests

```bash
cd backend
python -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

Each test runs against a fresh temporary SQLite database, so the dev DB is never touched.
