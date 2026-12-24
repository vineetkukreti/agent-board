# Loop and step-budget alerts

Agent Board flags a running agent that looks stuck. The ticket card shows a badge, and opening the ticket shows what is repeating.

| Badge | Meaning |
|-------|---------|
| **Looping** | The agent's latest calls are the same action, or the same cycle of 2 or 3 actions, 3 times in a row. |
| **Over budget** | The agent has made more than 200 tool calls on the ticket. |

Alerts are hints for a human. They never stop an agent or change a ticket's status. Each new alert is also written to the activity feed (`session.loop` or `session.step_budget`).

## Settings

Set these in the backend environment. A value of `0` turns that check off.

| Variable | Default | Meaning |
|----------|---------|---------|
| `LOOP_REPEAT_THRESHOLD` | `3` | Repeats in a row that count as a loop. `1` is treated as `2`. |
| `AGENT_STEP_BUDGET` | `200` | Tool calls one agent may make on a ticket. |

The budget default is a starting point, not a measured limit. Adjust it to the length of your agents' normal runs.

## Hooks you need

Alerts depend on the calls recorded by `hooks/track_tools.sh`. It has to be registered in `~/.claude/settings.json` for:

| Event | Matcher | Why |
|-------|---------|-----|
| `PreToolUse`, `PostToolUse` | `Agent` | Starts and ends the session that calls are linked to. |
| `PostToolUse` | `Edit\|Write\|Bash\|Read\|Grep\|Glob` | Records successful calls. |
| `PostToolUseFailure` | the same tools | Records failed calls. Without it, an agent retrying a failing command is invisible. |

`python3 hooks/setup_hooks.py` adds the last two rows. It does **not** add the first: it registers `track_agent.sh` for `Agent`, which creates tickets but no sessions. Without a session, calls are logged but never checked. Registering both scripts for `Agent` creates two tickets per agent run.

If `track_tools.sh` is already registered for some of these tools, the installer leaves that entry alone, so add any missing tools to its matcher yourself. Restart the flush daemon after updating.

## How it decides

- **Same action** means the same tool with exactly the same input. The hook stores a short hash of the input, ignoring the `description` text that Claude rewords on each retry. Three different edits to one file are not a loop.
- **Calls without a hash** (from older hooks or your own API client) are compared by command, if it is under 200 characters. Otherwise they never match.
- **Each subagent is checked separately**, so agents running in parallel do not hide each other's loops or share a budget.
- **A loop alert clears itself** when the agent does something else. A budget alert lasts until the session ends or moves to another ticket.
- **Re-sent batches are ignored.** Each call has a unique ID, so a retry by the flush daemon is not mistaken for a repeat.

## Limits

- Deliberate polling, such as checking CI with the same command, is flagged too.
- Cycles longer than 3 actions, and retries that change slightly each time, are only caught by the step budget.
- A Claude Code session is linked to one ticket at a time: the one for the most recently started agent. When several agents run at once, an alert can appear on another agent's ticket. `source_agent_id` in the API says which subagent it came from.

## API

`GET /api/v1/tracking/alerts` returns the alerts that are active now. Add `ticket_id=<id>` to filter, or `include_past=true` to include resolved alerts and ended sessions.

```json
{
  "data": [
    {
      "id": 7,
      "kind": "loop",
      "steps": 5,
      "detail": "Possible loop: Bash `npm test`",
      "ticket_id": 42,
      "ticket_title": "Fix cart total",
      "agent_id": 3,
      "agent_name": "Backend Dev",
      "source_agent_id": "a1b2c3",
      "session_id": "0f0e...",
      "is_active": true,
      "created_at": "2026-12-24 09:00:00",
      "updated_at": "2026-12-24 09:00:20",
      "resolved_at": null
    }
  ]
}
```

`steps` is the number of calls in the loop so far, or the total number of calls for a budget alert. The Socket.IO event `session.alert` fires when an alert opens or a loop clears.

## Tests

`backend/tests/test_loop_detection.py` replays the agent runs in `backend/tests/trajectories/` through the flush daemon's conversion and the real API, then checks the alerts and the ticket. Each run is sent in several batch sizes and must give the same result.

```bash
cd backend
pip install -r requirements-dev.txt
python -m pytest
```

To add a case, save a run as `.jsonl` in the format of `/tmp/agent-board-tool-buffer.jsonl`, with `session_id` set to `replay-session`, and add it to `test_replay`. Real buffers contain your commands and file paths, so replace anything private first. The included runs are synthetic.
