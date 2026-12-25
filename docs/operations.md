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
- Removes temp files (`/tmp/agent-board-tool-buffer.jsonl`, PID files)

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

# Check that a hook API key is configured
python3 tools/hook_key.py --check
```

### Hook API key

`track_tools.sh`, the flush daemon, the agent watcher and `ingest_sprint.py` share one API key. With the backend running, issue it with:

```bash
python3 tools/hook_key.py --admin-user <your admin>
```

It asks for the admin password (or reads `BOARD_ADMIN_PASS`) and saves the key to `~/.config/agent-board/hook_key`, readable only by you. Run it again to replace the key: the old one stops working at once, and nothing needs restarting.

| Variable | Purpose |
|----------|---------|
| `AGENT_BOARD_HOOK_KEY` | The key itself. Overrides the file. |
| `AGENT_BOARD_HOOK_KEY_FILE` | Use a different file. |

Without a key, tool calls stay in the buffer and are sent once a key exists. Agent starts and stops are not recorded.

**Upgrading:** older versions had this key in the source code, so it is public. The API now refuses it with `This key was published in the repository and is revoked`. After upgrading, restart the stack and run the command above once.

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
agent seeding or registration tools. They need your admin password, for example:

```bash
read -rs BOARD_ADMIN_PASS && export BOARD_ADMIN_PASS
python3 tools/seed_agents.py
```

### Can't reach the API from another machine

The backend listens on `127.0.0.1` only, because some read endpoints, including tickets, need no login. To accept other machines on a network you trust, set `BIND_HOST=0.0.0.0` in `backend/.env` and restart. For Docker Compose, remove `127.0.0.1:` from the `ports` entries in `docker-compose.yml`. On Render the backend listens on all interfaces automatically.

### Flush daemon not sending events

```bash
# Check if buffer file has data
cat /tmp/agent-board-tool-buffer.jsonl

# Check flush daemon logs
cat /tmp/agent-board-logs/flush.log

# Check if server is accepting tracking data
curl -s http://localhost:8001/api/v1/tracking/tool-usage
```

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
