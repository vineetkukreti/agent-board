# Ticket Lifecycle

A ticket is always in one of six states. The rules live in
`backend/app/services/ticket_lifecycle.py`, and every path that changes a status
uses them. `backend/tests/test_ticket_lifecycle.py` checks every pair of states
on each path, and checks that the diagram and table below match.

```mermaid
stateDiagram-v2
    [*] --> todo
    todo --> in_progress
    todo --> cancelled
    in_progress --> review
    in_progress --> done
    in_progress --> blocked
    in_progress --> todo
    in_progress --> cancelled
    blocked --> in_progress
    blocked --> cancelled
    review --> done
    review --> in_progress
    review --> cancelled
    done --> [*]
    cancelled --> [*]
```

| From | Allowed next states | Meaning |
| --- | --- | --- |
| `todo` | `in_progress`, `cancelled` | Not started. |
| `in_progress` | `review`, `done`, `blocked`, `todo`, `cancelled` | Being worked on. |
| `blocked` | `in_progress`, `cancelled` | Waiting on something else. |
| `review` | `done`, `in_progress`, `cancelled` | Waiting for verification. |
| `done` | none | Finished. Terminal. |
| `cancelled` | none | Abandoned. Terminal. |

Terminal tickets cannot be reopened; create a new ticket instead. Their other
fields (title, description, and so on) can still be edited.

## Changing a status

| Request | Behaviour |
| --- | --- |
| `POST /tickets/{id}/start`, `/review`, `/done` | Moves one ticket. `/done` takes an optional `close_summary` query parameter. |
| `POST /tickets/{id}/block` | Moves to `blocked` and records the reason, in one transaction. |
| `POST /tickets/{id}/unblock` | Resolves all active blockers and moves to `in_progress`. |
| `PUT /tickets/{id}` with `status` | Same rules. If the move is illegal, none of the other fields are saved. Sending the current status is not a transition. |
| `POST /tickets/bulk/status` | All or nothing. Tickets already in the target state are skipped and not counted in `updated`. |

Errors:

- `422`: the transition is not allowed. The message lists what is.
- `404`: the ticket, or any ticket in a bulk request, does not exist.
- `409`: another client changed the ticket between the read and the write. Reload and retry.

## Side effects

- Entering `done` or `cancelled` sets `closed_at` (UTC).
- Leaving `blocked` resolves the ticket's active blockers.
- Every transition writes a `ticket.<new state>` activity entry with the old and new state.

## What closes a ticket automatically

| Trigger | Closes from |
| --- | --- |
| Tracked session ends with status `completed` | `in_progress`, `review` |
| GitHub pull request that references the ticket is merged | Any non-terminal state |

A merged pull request is evidence outside the agent's control, so it may skip
states. A session ending only shows that the agent stopped, so it does not close
`todo` or `blocked` tickets, and neither trigger changes a `cancelled` one.

The board does not verify an agent's own claim of completion: an agent can call
`/done` on an `in_progress` ticket without a review. Use `review` for work that
needs checking.

## Creating tickets

`POST /tickets/` accepts any initial state, so existing work can be imported. A
ticket created in a terminal state gets `closed_at` immediately.
