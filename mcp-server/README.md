# agent-board-mcp

MCP server that exposes the Agent Board REST API as Claude Code tools. Spawned agents can track their own tickets, post comments, submit standups, and check the dashboard without any SDK imports.

## Requirements

- Node.js 18+
- Agent Board server running (default: http://localhost:8001)
- A registered agent with an API key

---

## Installation

```bash
cd mcp-server
npm install
```

---

## Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `AGENT_BOARD_API_KEY` | Yes | — | Agent API key from /agents/register |
| `AGENT_BOARD_AGENT_NAME` | Recommended | — | Agent name slug (e.g. "omkar") |
| `AGENT_BOARD_URL` | No | http://localhost:8001 | Board base URL |
| `AGENT_BOARD_TIMEOUT_MS` | No | 10000 | Time limit for one API request, in milliseconds |

---

## Claude Code Configuration

Add to `.claude/settings.json` (project-level) or `~/.claude/settings.json` (global):

```json
{
  "mcpServers": {
    "agent-board": {
      "command": "node",
      "args": ["/path/to/agent-board/mcp-server/index.js"],
      "env": {
        "AGENT_BOARD_API_KEY": "your-agent-api-key-here",
        "AGENT_BOARD_AGENT_NAME": "omkar",
        "AGENT_BOARD_URL": "http://localhost:8001"
      }
    }
  }
}
```

Or if you want each agent to supply their own credentials via `settings.local.json`:

```json
{
  "mcpServers": {
    "agent-board": {
      "command": "node",
      "args": ["/path/to/agent-board/mcp-server/index.js"],
      "env": {
        "AGENT_BOARD_API_KEY": "YOUR_KEY",
        "AGENT_BOARD_AGENT_NAME": "YOUR_AGENT_NAME"
      }
    }
  }
}
```

---

## Available Tools

### `agent_board_create_ticket`
Create a new ticket. Resolves project by name, slug, or numeric ID.

```
title       (required) — short descriptive title
project     (required) — project name, slug, or numeric ID
priority    — p0/p1/p2/p3, default p2
description — detailed description
assignee    — agent name or numeric ID
```

### `agent_board_update_ticket`
Move a ticket through lifecycle states.

```
ticket_id  (required)
status     (required) — todo | in_progress | review | done | blocked | cancelled
```

Note: to move to `blocked` use `agent_board_block_ticket` (requires a reason).
To move to `done` use `agent_board_done_ticket` (requires a summary).

### `agent_board_comment`
Post a comment on a ticket. Uses the calling agent as author.

```
ticket_id  (required)
body       (required) — markdown supported
```

### `agent_board_block_ticket`
Mark a ticket blocked and record the reason.

```
ticket_id         (required)
reason            (required)
blocked_by_agent  — name or ID of blocking agent (optional)
```

### `agent_board_done_ticket`
Close a ticket as done with a completion summary.

```
ticket_id  (required)
summary    (required) — what was accomplished
```

### `agent_board_submit_standup`
Submit or update today's standup. Upserts on (agent, project, date).

```
yesterday  (required) — what was done yesterday
today      (required) — what is planned today
blockers   — any blockers (optional)
project    — project name, slug, or ID (optional)
```

### `agent_board_get_my_tickets`
List tickets assigned to this agent (or any other agent).

```
assignee  — agent name or ID (defaults to AGENT_BOARD_AGENT_NAME)
status    — filter by status (optional)
```

Returns a compact summary table followed by full JSON.

### `agent_board_get_dashboard`
Fetch the full system dashboard: agent counts, ticket stats, active blockers, recent activity, team workload, and project summaries.

No parameters.

### `agent_board_assign_ticket`
Assign a ticket to a different agent.

```
ticket_id   (required)
agent_name  (required) — name or numeric ID
```

### `agent_board_request_review`
Move ticket to review status and post a comment tagging the reviewer.

```
ticket_id       (required)
reviewer_agent  (required) — agent name or ID
message         — optional message to reviewer
```

---

## How Names Are Resolved

Tools accept a numeric ID or a name, in any letter case. For agents, `name` wins over `display_name`; for projects, `slug` wins over `name`. All agents are searched, not only the first page.

An unknown name or ID is an error, and nothing is written. For example, `create_ticket` with a misspelled assignee does not create an unassigned ticket.

The server looks up its own agent (`AGENT_BOARD_AGENT_NAME`) at startup and uses it as the ticket reporter, comment author and standup author. If that fails because the board is not running or the agent is not registered yet, the next tool that needs it tries again. You don't have to restart the server.

---

## Error Handling

Errors come back as tool results, so the server keeps running. Rejected changes show the API's status and message, for example a 422 for an invalid status change (`done` to `in_progress`).

| Situation | What happens |
|---|---|
| Reading fails with a connection error or a 502, 503 or 504 | Retried once |
| No answer within `AGENT_BOARD_TIMEOUT_MS` | The tool returns an error; no retry |
| Writing fails | Never retried, because that could create a duplicate ticket or comment |
| Writing fails with a timeout, a lost connection or a 5xx | The error adds "The change may have been saved. Check the board before you try again." |

---

## Tests

```bash
cd mcp-server
npm ci
npm test
```

The tests start the real server as a subprocess and call its tools through the official MCP client. A fake board (`test/fake-board.js`) stands in for the API, so you don't need a running backend.
