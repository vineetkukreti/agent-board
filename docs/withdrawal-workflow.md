# Ticket Withdrawal & Cleanup Verification

When a request is withdrawn after work has already been written, simply marking the original ticket `cancelled` leaves ambiguous code, routes, or flags in the repository. Agent Board provides a structured withdrawal workflow that records **what must go** and **what must stay**, opens a linked cleanup follow-up ticket when work already exists, and prevents that cleanup ticket from closing until both lists have been verified.

---

## Behavior by Ticket State

### 1. Withdrawn before any work (no follow-up needed)

If a ticket has no recorded work — for example, it is still in `todo` (or `in_progress` with no agent sessions, tool usage logs, ticket metrics, linked pull requests, or close history) — and no `must_remove` items are supplied:

- `POST /api/v1/tickets/{ticket_id}/withdraw` cancels the ticket directly.
- Any active blockers on the ticket are resolved.
- No follow-up cleanup ticket is created (`followup_created: false`, `followup_ticket: null`).

### 2. Withdrawn after work exists (cleanup follow-up opened)

A ticket is treated as having existing work when any of the following is true:

- Its status is `done` or `review`.
- It has close history (`closed_at` or `close_summary`).
- It has a linked pull request (`pr_url` or `pr_number` in metadata).
- It has recorded rows in `agent_sessions`, `tool_usage_log`, or `ticket_metrics`.

Withdrawing such a ticket requires a non-empty `must_remove` list (otherwise the API responds with `422`). It also accepts an optional `must_keep` list:

- **`must_remove` ("What must go"):** required list of concrete changes/artifacts to remove.
- **`must_keep` ("What must stay"):** optional list of related behavior, migrations, or shared helpers that must remain intact. If omitted or empty, Agent Board explicitly records `must_keep_answered: false` and renders **`not answered`** in both the follow-up ticket description and `withdrawal_cleanup.must_keep_display`.

In one atomic transaction, Agent Board:

1. Moves the original ticket to `cancelled` and records the withdrawal summary in `metadata.withdrawal`.
2. Creates a linked follow-up cleanup ticket (`parent_id = original_id`, tag `withdrawal-cleanup`) containing both lists plus any file paths recorded in `tool_usage_log` for the original ticket.
3. Places the follow-up ticket in the original sprint only if that sprint is still `planning` or `active`; if the original sprint is already `completed` or `cancelled`, it attaches the follow-up to the project's active sprint (or leaves it in the backlog) so completed sprint scope is not altered.

---

## Closing a Cleanup Follow-Up Ticket

A withdrawal cleanup ticket cannot move to `done` until **both** verification checks are recorded as verified (`must_remove` and `must_keep`) — even when `must_keep` was left `"not answered"` (in which case the check confirms no unrelated behavior was broken or removed unintentionally).

This close gate is enforced across every close path:

- `POST /api/v1/tickets/{id}/done` (returns `422` if either check is missing; also supports passing checks inline in the JSON body).
- `PUT /api/v1/tickets/{id}` with `status: "done"` (returns `422`; also preserves protected `withdrawal_cleanup` metadata on metadata updates).
- `POST /api/v1/tickets/bulk/status` with `status: "done"` (atomically returns `422` without updating any ticket if any target is an unverified cleanup ticket).
- `POST /api/v1/tracking/sessions/{session_id}/end` with `status: "completed"` (holds the cleanup ticket in `review` and returns `ticket_auto_closed: false` with `pending_withdrawal_checks` until both checks are verified).
- GitHub `pull_request` merge webhooks (holds the cleanup ticket in `review` and posts a comment listing pending checks instead of auto-closing).

---

## API Reference

### Withdraw a ticket

```bash
curl -X POST http://localhost:8001/api/v1/tickets/42/withdraw \
  -H "Authorization: Bearer <token-or-api-key>" \
  -H "Content-Type: application/json" \
  -d '{
    "reason": "Product decided to roll back the beta banner",
    "must_remove": [
      "Remove BillingBanner component",
      "Remove GET /api/v1/banner route"
    ],
    "must_keep": [
      "Keep invoice table migration"
    ]
  }'
```

### Record verification checks

```bash
curl -X POST http://localhost:8001/api/v1/tickets/43/withdrawal-checks \
  -H "Authorization: Bearer <token-or-api-key>" \
  -H "Content-Type: application/json" \
  -d '{
    "must_remove_verified": true,
    "must_remove_note": "Deleted BillingBanner.jsx and banner route",
    "must_keep_verified": true,
    "must_keep_note": "Verified invoice migration and tests still pass"
  }'
```

### Inspect withdrawal / cleanup status

```bash
curl http://localhost:8001/api/v1/tickets/43/withdrawal
```

### Close with inline checks

```bash
curl -X POST http://localhost:8001/api/v1/tickets/43/done \
  -H "Authorization: Bearer <token-or-api-key>" \
  -H "Content-Type: application/json" \
  -d '{
    "close_summary": "Rollback verified",
    "must_remove_checked": true,
    "must_remove_note": "Removed banner UI and endpoint",
    "must_keep_checked": true,
    "must_keep_note": "Invoice migration untouched"
  }'
```

---

## Python Agent SDK

`tools/agent_sdk.py` exposes matching helpers on `AgentBoard`:

```python
from tools.agent_sdk import AgentBoard

board = AgentBoard(agent_name="cleanup-bot")

res = board.withdraw_ticket(
    42,
    reason="Rolled back beta banner",
    must_remove=["Remove BillingBanner component"],
    must_keep=[],  # recorded as "not answered"
)
followup_id = res["followup_ticket"]["id"]

board.start_ticket(followup_id)
board.record_withdrawal_checks(
    followup_id,
    must_remove_verified=True,
    must_remove_note="Deleted component and references",
    must_keep_verified=True,
    must_keep_note="Confirmed full test suite passes with no regressions",
)
board.done_ticket(followup_id, summary="Cleanup verified")
```

---

## Running the Backend Tests

Install backend dependencies plus `pytest` and `httpx`, then run `pytest` from `backend/`:

```bash
cd backend
pip install -r requirements.txt pytest httpx
pytest -v
```
