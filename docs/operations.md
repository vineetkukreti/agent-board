# Agent Board — Operations Guide

## Quick Start

```bash
cd ~/Desktop/projects/agent-board

# Start everything
./agent-board.sh start

# Check what's running
./agent-board.sh status

# Stop everything
./agent-board.sh stop
```

---

## Commands

### `./agent-board.sh start`

Starts the full Agent Board stack in the correct order:

1. **Kills** any leftover processes on ports 8001 and 5174
2. **Server** — FastAPI backend (`backend/run.py`) on port 8001
3. **Client** — Vite React dev server (`frontend/`) on port 5174
4. **Waits** for the server to be ready (up to 15s)
5. **Agent Watcher** — scans for Claude Code agents every 30s and auto-registers them
6. **Flush Daemon** — reads tool usage buffer from `/tmp/agent-board-tool-buffer.jsonl` and POSTs events to the API every 5s
7. **Hooks** — installs Claude Code hooks (`hooks/setup_hooks.py`) so agent activity is tracked automatically

If a component is already running, it will be skipped (idempotent).

### `./agent-board.sh stop`

Gracefully shuts down all components:

- Sends `SIGTERM` to each process and waits up to 5s
- Falls back to `SIGKILL` if a process doesn't exit
- Cleans up any straggler processes on ports 8001/5174
- Removes PID files and preserves queued tool events for the next start

### `./agent-board.sh restart`

Runs `stop` then `start` with a 1s pause in between.

### `./agent-board.sh status`

Shows the running state of each component:

```
Agent Board Status

  ● Server       — running (pid 12345) (port 8001)
  ● Client       — running (pid 12346) (port 5174)
  ● Watcher      — running (pid 12347)
  ● Flush daemon — running (pid 12348)
```

A green `●` means running, red `●` means stopped.

### `./agent-board.sh logs`

Tails all log files simultaneously. Press `Ctrl+C` to stop.

```bash
./agent-board.sh logs
```

To view logs for a single component:

```bash
tail -f /tmp/agent-board-logs/server.log
tail -f /tmp/agent-board-logs/client.log
tail -f /tmp/agent-board-logs/watcher.log
tail -f /tmp/agent-board-logs/flush.log
```

---

## Architecture

### Components

| Component | Process | Port | Interval | Purpose |
|-----------|---------|------|----------|---------|
| Server | `python run.py` | 8001 | — | FastAPI backend + SQLite database |
| Client | `npm run dev` | 5174 | — | React frontend (Vite dev backend) |
| Watcher | `agent_watcher.py` | — | 30s | Auto-detects and registers Claude Code agents |
| Flush Daemon | `flush_daemon.py` | — | 5s | Batches tool usage events and sends to API |
| Hooks | `track_tools.sh` | — | per event | Claude Code hook that logs agent activity |

### File Locations

| What | Path |
|------|------|
| Main script | `./agent-board.sh` |
| PID files | `/tmp/agent-board-pids/{server,client,watcher,flush}.pid` |
| Log files | `/tmp/agent-board-logs/{server,client,watcher,flush}.log` |
| Tool buffer | `/tmp/agent-board-tool-buffer.jsonl` |
| Hook scripts | `./hooks/track_tools.sh`, `./hooks/track_agent.sh` |
| Hook installer | `./hooks/setup_hooks.py` |
| Agent watcher | `./tools/agent_watcher.py` |

### Startup Flow

```
agent-board.sh start
│
├─ Kill port 8001, 5174 (cleanup)
│
├─ Start Server (FastAPI)
│   └─ Log → /tmp/agent-board-logs/server.log
│
├─ Start Client (Vite)
│   └─ Log → /tmp/agent-board-logs/client.log
│
├─ Wait for server on port 8001 (max 15s)
│
├─ Start Agent Watcher (every 30s)
│   └─ Log → /tmp/agent-board-logs/watcher.log
│
├─ Start Flush Daemon (every 5s)
│   └─ Log → /tmp/agent-board-logs/flush.log
│
└─ Install Claude Code hooks
```

### Shutdown Flow

```
agent-board.sh stop
│
├─ Stop Flush Daemon   (SIGTERM → wait 5s → SIGKILL)
├─ Stop Agent Watcher  (SIGTERM → wait 5s → SIGKILL)
├─ Stop Client         (SIGTERM → wait 5s → SIGKILL)
├─ Stop Server         (SIGTERM → wait 5s → SIGKILL)
│
├─ Kill stragglers on port 8001, 5174
└─ Clean up temp files
```

---

## Troubleshooting

### Server won't start

```bash
# Check what's using the port
lsof -i :8001

# Check server logs
cat /tmp/agent-board-logs/server.log

# Verify venv exists
ls backend/venv/bin/activate
```

### Client won't start

```bash
# Check what's using the port
lsof -i :5174

# Check client logs
cat /tmp/agent-board-logs/client.log

# Reinstall dependencies
cd frontend && npm install
```

### Hooks not tracking agents

```bash
# Check if hooks are installed
cat ~/.claude/settings.json | python3 -m json.tool | grep track

# Reinstall hooks manually
python3 hooks/setup_hooks.py

# Check hook logs
cat /tmp/agent-board-hooks.log
```

### Agent API keys

`tools/agent_keys.json` is committed only as a dummy placeholder so new
developers can see the expected shape:

```json
{
  "arjun": "replace-with-local-agent-api-key"
}
```

Real values are generated locally when agents are registered and must not be
committed. The file is listed in `.gitignore`; if you generate real keys, keep
them on your machine only. To refresh local keys, start the backend and run the
agent seeding or registration tools, for example:

```bash
python3 tools/seed_agents.py
```

### Flush daemon not sending events

```bash
# Count queued records without printing commands or paths
wc -l /tmp/agent-board-tool-buffer.jsonl
tail -n 30 /tmp/agent-board-logs/flush.log
```

Stop and restart preserve the queue. The next daemon retries it on the next
flush cycle. The queue lives in `/tmp`, so a reboot or system cleanup can
still remove it. Treat its contents as sensitive.

Update `track_tools.sh` and `flush_daemon.py` together and restart the daemon.
Both use the buffer's `.lock` file to coordinate writes. A separate
`.flush.lock` keeps two daemons from sending the same batch concurrently.
Leave both files in place while hooks or daemons are running.

The daemon removes the uploaded prefix only after the API acknowledges the
full event count. Events appended during upload wait for the next cycle.
A timeout, partial acknowledgment or local write failure leaves the batch
queued. If the server already committed those events, retrying can duplicate
them. Repeated HTTP 422 errors require checking the queued records locally.

Run the isolated hook tests from the repository root with Python 3.11+
using `python3 -m unittest discover -s hooks/tests -v`.

### Force kill everything

If things are stuck, force-kill all components:

```bash
./agent-board.sh stop

# If still hanging:
kill -9 $(lsof -ti :8001) 2>/dev/null
kill -9 $(lsof -ti :5174) 2>/dev/null
rm -rf /tmp/agent-board-pids/
```

---

## Access

| Resource | URL | Access |
|----------|-----|--------|
| Frontend | http://localhost:5174 | Create the first admin on a fresh database, then sign in |
| Backend API | http://localhost:8001/api/v1 | Admin session token or agent API key, depending on endpoint |
| API Docs | http://localhost:8001/docs | Browser docs for local development |
