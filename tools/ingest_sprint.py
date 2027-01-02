#!/usr/bin/env python3
"""
ingest_sprint.py — Parse a SPRINT_*.md file and create sprint + tickets on Agent Board.

Parses the markdown table format used by Manish/agents to plan sprints,
creates the sprint on the board, registers missing agents, and creates
all tickets with proper assignments.

Running it again for the same file is safe: a sprint with the same name in the
same project is reused, and only tickets that are not on the board yet are added.

Usage:
    python tools/ingest_sprint.py /path/to/SPRINT_1.md
    python tools/ingest_sprint.py /path/to/SPRINT_1.md --dry-run
    python tools/ingest_sprint.py /path/to/SPRINT_1.md --activate
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

API = "http://localhost:8001/api/v1"
# Permanent hook API key
API_KEY = "MM43kZ6ho5cjbSNprP9vjkj8vxgbCpFciWi-og7w0X4"

PRIORITY_MAP = {"p0": "p0", "p1": "p1", "p2": "p2", "p3": "p3"}
SIZE_TO_PRIORITY = {"tiny": "p3", "s": "p2", "m": "p1", "l": "p0", "xl": "p0"}


def api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """Make an API call. Returns (status_code, response_dict)."""
    url = f"{API}{path}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
        except Exception:
            body = {"detail": str(e)}
        return e.code, body
    except Exception as e:
        return -1, {"error": str(e)}


# Column order assumed for rows outside a recognised ticket table.
DEFAULT_COLUMNS = ["id", "title", "description", "squad", "size", "dependencies", "status"]
REQUIRED_COLUMNS = {"id", "title", "squad"}


def _split_row(line: str, keep_code: bool = False) -> list[str]:
    """Split a markdown table row into cells. `\\|` is a literal pipe.

    With keep_code, pipes inside `code spans` do not split the row either.
    """
    pattern = r"`[^`]*`|\\\||[^|]" if keep_code else r"\\\||[^|]"
    row = line.strip().removeprefix("|")
    cells, cell = [], ""
    for token in re.findall(pattern + r"|\|", row):
        if token == "|":
            cells.append(cell.strip())
            cell = ""
        else:
            cell += token.replace("\\|", "|")
    if cell.strip():  # the closing pipe is optional
        cells.append(cell.strip())
    return cells


def _parse_squad(squad: str) -> tuple[str, list[str]]:
    """Return (lead, executors) from a cell like `Lead: Asha. Executor: Ravi`."""
    squad = squad.replace("*", "")
    nobody = ("tbd", "none", "unassigned")
    lead_m = re.search(r"Lead:\s*@?(\w[\w-]*)", squad)
    lead = lead_m.group(1).lower() if lead_m else ""
    if lead in nobody:
        lead = ""
    executors = []
    exec_m = re.search(r"Exec(?:utor)?[s]?:\s*(.+)", squad)
    if exec_m:
        skip = ("and", "parallel", "each", "split", "by", "page")
        names = re.findall(r"\w[\w-]*", exec_m.group(1))
        executors = [n.lower() for n in names if n.lower() not in skip + nobody]
    return lead, executors


def _parse_backlog(text: str) -> tuple[list[dict], list[str]]:
    """Read every ticket table. Returns (tickets, warnings about skipped rows)."""
    tickets: list[dict] = []
    warnings: list[str] = []
    priority = "p2"
    columns: list[str] | None = None  # columns of the ticket table we are inside
    in_table = in_fence = False

    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if in_fence:
            continue

        if not line.lstrip().startswith("|"):
            in_table, columns = False, None
            m = re.match(r"#{2,4}\s+P([0-3])\b", line, re.IGNORECASE)
            if m:
                priority = f"p{m.group(1)}"
            continue

        cells = _split_row(line)
        if not in_table:
            in_table = True
            header = [c.strip("*` ").lower() for c in cells]
            if REQUIRED_COLUMNS <= set(header):
                columns = header
                continue
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue

        expected = columns or DEFAULT_COLUMNS
        if len(cells) > len(expected):
            cells = _split_row(line, keep_code=True)
        if columns is None:
            # Not a ticket table, unless the row itself is unmistakably a ticket.
            if len(cells) != len(expected) or not re.fullmatch(r"\w+-\d+", cells[0]):
                continue
        elif len(cells) > len(expected):
            warnings.append(
                f"line {number}: {len(cells)} cells but {len(expected)} columns "
                f"(write a literal pipe as \\|): {line.strip()[:60]}"
            )
            continue

        row = dict(zip(expected, cells + [""] * (len(expected) - len(cells))))
        ticket_id = row["id"].strip("*` ")
        if not re.fullmatch(r"(?=.*\d)\w[\w.-]*", ticket_id) or not row["title"]:
            warnings.append(f"line {number}: needs an ID with a number (T1, TASK-001) and a title: {line.strip()[:60]}")
            continue

        lead, executors = _parse_squad(row["squad"])
        tickets.append({
            "external_id": ticket_id,
            "title": f"[{ticket_id}] {row['title']}",
            "description": f"{row.get('description', '')}\n\nSquad: {row['squad']}\n"
                           f"Size: {row.get('size', '').lower()}\nDependencies: {row.get('dependencies', '')}",
            "priority": priority,
            "assignee_name": executors[0] if executors else lead,
            "lead": lead,
            "executors": executors,
            "status": "todo",
        })
    return tickets, warnings


def parse_sprint_md(filepath: str) -> dict:
    """Parse a SPRINT_*.md file into structured data. Handles multiple formats.

    `warnings` lists ticket rows that could not be read, with line numbers.
    """
    text = Path(filepath).read_text(encoding="utf-8")

    result = {
        "name": Path(filepath).stem,
        "goal": "",
        "start_date": "",
        "end_date": "",
        "tickets": [],
        "warnings": [],
    }

    # ── Extract sprint name from H1 ──
    m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    if m:
        result["name"] = m.group(1).strip()

    # ── Extract dates — multiple formats ──
    # Format 1: | Start Date | 2026-03-31 |
    for m in re.finditer(r"\|\s*Start Date\s*\|\s*(\d{4}-\d{2}-\d{2})", text):
        result["start_date"] = m.group(1)
    for m in re.finditer(r"\|\s*End Date\s*\|\s*(\d{4}-\d{2}-\d{2})", text):
        result["end_date"] = m.group(1)

    # Format 2: **Sprint:** 3 days (Mar 30 – Apr 1)  or  (2026-03-30 – 2026-04-01)
    if not result["start_date"]:
        m = re.search(r"\*\*Sprint:\*\*.*?\((.+?)\)", text)
        if m:
            date_range = m.group(1)
            dates = re.findall(r"(\w+\s+\d+)", date_range)
            iso_dates = re.findall(r"(\d{4}-\d{2}-\d{2})", date_range)
            if iso_dates:
                result["start_date"] = iso_dates[0]
                if len(iso_dates) > 1:
                    result["end_date"] = iso_dates[1]
            elif len(dates) >= 2:
                # Convert "Mar 30" style to ISO
                import datetime
                year = "2026"
                ym = re.search(r"(\d{4})", text[:200])
                if ym:
                    year = ym.group(1)
                for i, d in enumerate(dates[:2]):
                    try:
                        dt = datetime.datetime.strptime(f"{d} {year}", "%b %d %Y")
                        if i == 0:
                            result["start_date"] = dt.strftime("%Y-%m-%d")
                        else:
                            result["end_date"] = dt.strftime("%Y-%m-%d")
                    except ValueError:
                        pass

    # Format 3: inline dates like **Date:** 2026-03-30
    if not result["start_date"]:
        m = re.search(r"\*\*Date:\*\*\s*(\d{4}-\d{2}-\d{2})", text)
        if m:
            result["start_date"] = m.group(1)

    # ── Extract goal — multiple formats ──
    # Format 1: ## North Star followed by **"quote"**
    m = re.search(r'##\s+North Star\s*\n+\*\*"(.+?)"\*\*', text)
    if m:
        result["goal"] = m.group(1).strip()

    # Format 2: ### Problem Statement paragraph
    if not result["goal"]:
        m = re.search(r"###\s+Problem Statement\s*\n+(.+?)(?:\n\n|\n###)", text, re.DOTALL)
        if m:
            result["goal"] = m.group(1).strip()[:300]

    # Format 3: | North Star | value |
    if not result["goal"]:
        m = re.search(r"\|\s*North Star\s*\|\s*(.+?)\s*\|", text)
        if m:
            result["goal"] = m.group(1).strip().strip('"')

    # ── Parse tickets — Format 1: | ID | Title | Description | Squad | Size | Deps | Status |
    result["tickets"], result["warnings"] = _parse_backlog(text)

    # ── Parse tickets — Format 2: | Time | Agent | Task | What |
    if not result["tickets"]:
        task_counter = 0
        current_day = ""
        for line in text.splitlines():
            # Detect day headers like "### Day 1 — Monday"
            day_m = re.match(r"###\s+(Day\s+\d+.*)", line)
            if day_m:
                current_day = day_m.group(1).strip()

            # Parse: | AM | Rahul | T1 | Extract compute_retrievability |
            m = re.match(r"\|\s*(\w+)\s*\|\s*(\w+)\s*\|\s*(T\d+|—)\s*\|\s*(.+?)\s*\|", line)
            if m:
                time_slot = m.group(1).strip()
                agent_name = m.group(2).strip().lower()
                task_id = m.group(3).strip()
                what = m.group(4).strip()

                # Skip header rows and review-only rows
                if time_slot.lower() in ("time", "---") or task_id == "—" or agent_name in ("agent", "---"):
                    continue

                task_counter += 1
                result["tickets"].append({
                    "external_id": task_id,
                    "title": f"[{task_id}] {what[:80]}",
                    "description": f"{what}\n\nDay: {current_day}\nTime: {time_slot}\nAgent: {agent_name}",
                    "priority": "p1",
                    "assignee_name": agent_name,
                    "lead": agent_name,
                    "executors": [agent_name],
                    "status": "todo",
                })

    return result


def resolve_or_create_agent(name: str, existing: dict[str, int]) -> int | None:
    """Find or create an agent, return agent_id."""
    if name in existing:
        return existing[name]

    # Try to find in the API
    sc, body = api("GET", f"/agents/?per_page=200")
    if sc == 200:
        for a in body.get("data", []):
            existing[a["name"]] = a["id"]
            if a["name"] == name:
                return a["id"]

    # Create new agent. Not /tracking/auto-register: that also opens a session and
    # a ticket, and fails without a project directory. The agent has not started yet.
    sc, body = api("POST", "/agents/register", {"name": name, "display_name": name.replace("-", " ").title()})
    if sc == 201:
        existing[name] = body["agent"]["id"]
        return existing[name]

    return None


def resolve_project(cwd: str) -> int | None:
    """Find or create project from cwd path."""
    slug = cwd.rstrip("/").split("/")[-1].lower()
    sc, body = api("GET", "/projects/")
    if sc == 200:
        for p in body.get("data", []):
            if p.get("slug", "").lower() == slug or p.get("name", "").lower() == slug:
                return p["id"]

    # Create project
    name = slug.replace("-", " ").replace("_", " ").title()
    sc, body = api("POST", "/projects/", {"name": name, "slug": slug, "description": f"Auto-created from sprint ingest"})
    if sc == 201:
        return body.get("id")
    return None


class IngestError(Exception):
    """The board's current state could not be read, or must not be changed."""


def acquire_ingest_lock():
    """Wait until no other ingest runs on this machine. Close the result to release.

    The Write hook and the watcher can pick up the same file at the same moment;
    without this both would see "no such sprint" and create it twice.
    """
    handle = open(__file__, "rb")
    try:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX)
    except ImportError:  # Windows has no flock
        pass
    return handle


def ticket_metadata(sprint_name: str, ticket: dict) -> str:
    """Metadata that ties a board ticket to its row, even if it is renamed or moved."""
    return json.dumps({"sprint_plan": sprint_name, "sprint_task_id": ticket["external_id"]})


def _task_id_on_board(ticket: dict, sprint_name: str, sprint_id: int) -> str | None:
    """Which row of this sprint plan a board ticket came from, if any."""
    try:
        metadata = json.loads(ticket.get("metadata") or "{}")
    except ValueError:
        metadata = {}
    if isinstance(metadata, dict) and "sprint_task_id" in metadata:
        return metadata["sprint_task_id"] if metadata.get("sprint_plan") == sprint_name else None
    # Tickets created before the metadata existed only have the title prefix.
    if ticket.get("sprint_id") == sprint_id:
        m = re.match(r"\[([^\]]+)\]", ticket.get("title") or "")
        return m.group(1) if m else None
    return None


def plan_ingest(project_id: int, sprint_data: dict) -> tuple[dict | None, list[dict]]:
    """Compare a parsed file with the board.

    Returns (existing sprint or None, tickets that still have to be created).
    Raises IngestError rather than guessing, because a wrong guess duplicates work.
    """
    name = sprint_data["name"]
    sc, body = api("GET", f"/sprints/?project_id={project_id}")
    if sc != 200:
        raise IngestError(f"Could not list sprints ({sc}): {body}")
    matches = [s for s in body["data"] if s["name"] == name]
    if not matches:
        return None, sprint_data["tickets"]
    closed = ("completed", "cancelled")
    sprint = next((s for s in matches if s["status"] not in closed), matches[0])

    on_board: Counter = Counter()
    page = pages = 1
    while page <= pages:
        sc, body = api("GET", f"/tickets/?project_id={project_id}&per_page=200&page={page}")
        if sc != 200:
            raise IngestError(f"Could not list tickets ({sc}): {body}")
        on_board.update(_task_id_on_board(t, name, sprint["id"]) for t in body["data"])
        pages = body["pagination"]["pages"]
        page += 1

    # Count instead of using a set: a day-by-day plan can list one task twice.
    missing = []
    for t in sprint_data["tickets"]:
        if on_board[t["external_id"]] > 0:
            on_board[t["external_id"]] -= 1
        else:
            missing.append(t)

    if missing and sprint["status"] in closed:
        ids = ", ".join(t["external_id"] for t in missing)
        raise IngestError(
            f"Sprint '{name}' (#{sprint['id']}) is already {sprint['status']}, so {ids} "
            "was not added. Give the sprint a new name in the file to start a new one."
        )
    return sprint, missing


def main():
    parser = argparse.ArgumentParser(description="Ingest a SPRINT_*.md file into Agent Board")
    parser.add_argument("file", help="Path to the SPRINT markdown file")
    parser.add_argument("--project", default="", help="Project directory path (for project detection)")
    parser.add_argument("--activate", action="store_true", help="Activate the sprint after creation")
    parser.add_argument("--dry-run", action="store_true", help="Parse and print, don't create anything")
    args = parser.parse_args()

    filepath = args.file
    if not Path(filepath).exists():
        print(f"File not found: {filepath}")
        sys.exit(1)

    print(f"Parsing {filepath}...")
    sprint_data = parse_sprint_md(filepath)

    print(f"\n{'='*60}")
    print(f"  Sprint: {sprint_data['name']}")
    print(f"  Goal:   {sprint_data['goal'][:80]}")
    print(f"  Dates:  {sprint_data['start_date']} → {sprint_data['end_date']}")
    print(f"  Tickets: {len(sprint_data['tickets'])}")
    print(f"{'='*60}\n")

    for warning in sprint_data["warnings"]:
        print(f"  WARNING: skipped {warning}")

    # Count by priority
    by_p = {}
    for t in sprint_data["tickets"]:
        by_p[t["priority"]] = by_p.get(t["priority"], 0) + 1
    for p in sorted(by_p):
        print(f"  {p.upper()}: {by_p[p]} tickets")

    # List agents
    agents_needed = set()
    for t in sprint_data["tickets"]:
        if t["assignee_name"]:
            agents_needed.add(t["assignee_name"])
    print(f"\n  Agents needed: {len(agents_needed)} — {', '.join(sorted(agents_needed))}")

    if args.dry_run:
        print("\n--- DRY RUN — tickets ---")
        for t in sprint_data["tickets"]:
            print(f"  [{t['priority']}] {t['external_id']:10s} {t['title'][:50]:50s} → {t['assignee_name']}")
        return

    if not sprint_data["tickets"]:
        print("\nERROR: No tickets found, so nothing was created. A ticket table needs the columns ID, Title and Squad.")
        sys.exit(1)

    with acquire_ingest_lock():
        ingest(args, sprint_data)


def ingest(args: argparse.Namespace, sprint_data: dict) -> None:
    """Create whatever the board is missing. Exits with status 1 on failure."""
    # Resolve project
    project_path = args.project or str(Path(args.file).parent)
    project_id = resolve_project(project_path)
    if not project_id:
        print("ERROR: Could not resolve project")
        sys.exit(1)
    print(f"\n  Project ID: {project_id}")

    # Reuse the sprint if it is on the board already, otherwise create it
    try:
        sprint, new_tickets = plan_ingest(project_id, sprint_data)
    except IngestError as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    if sprint:
        known = len(sprint_data["tickets"]) - len(new_tickets)
        print(f"  Sprint ID: {sprint['id']} (already on the board with {known} of these tickets)")
        if sprint["status"] != "planning":
            args.activate = False  # already started, or finished
    else:
        sc, sprint = api("POST", "/sprints/", {
            "name": sprint_data["name"],
            "goal": sprint_data["goal"],
            "project_id": project_id,
            "start_date": sprint_data["start_date"],
            "end_date": sprint_data["end_date"],
        })
        if sc != 201:
            print(f"ERROR creating sprint: {sprint}")
            sys.exit(1)
        print(f"  Sprint ID: {sprint['id']}")
    sprint_id = sprint["id"]

    if args.activate:
        api("POST", f"/sprints/{sprint_id}/activate")
        print("  Sprint activated!")

    # Resolve agents
    print("\n  Registering agents...")
    agent_cache: dict[str, int] = {}
    for name in sorted({t["assignee_name"] for t in new_tickets if t["assignee_name"]}):
        aid = resolve_or_create_agent(name, agent_cache)
        if aid:
            print(f"    {name}: id={aid}")
        else:
            print(f"    {name}: FAILED")

    # Create tickets
    print(f"\n  Creating {len(new_tickets)} tickets...")
    created = 0
    failed = 0
    for t in new_tickets:
        assignee_id = agent_cache.get(t["assignee_name"])
        payload = {
            "title": t["title"],
            "description": t["description"],
            "priority": t["priority"],
            "status": "todo",
            "project_id": project_id,
            "sprint_id": sprint_id,
            "metadata": ticket_metadata(sprint_data["name"], t),
        }
        if assignee_id:
            payload["assignee_id"] = assignee_id

        sc, body = api("POST", "/tickets/", payload)
        if sc == 201:
            created += 1
            print(f"    #{body['id']:3d} [{t['priority']}] {t['title'][:50]} → {t['assignee_name']}")
        else:
            failed += 1
            print(f"    FAIL: {t['title'][:40]} — {body}")

    print(f"\n{'='*60}")
    print(f"  DONE: {created} tickets created, {failed} failed")
    print(f"  Sprint '{sprint_data['name']}' ready on the board!")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
