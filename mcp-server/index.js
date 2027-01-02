#!/usr/bin/env node
/**
 * Agent Board MCP Server
 *
 * Exposes Agent Board REST API as MCP tools so Claude Code agents
 * can track their own work without any SDK imports.
 *
 * Environment variables:
 *   AGENT_BOARD_API_KEY   — agent API key (required)
 *   AGENT_BOARD_AGENT_NAME — agent name slug (e.g. "omkar", "rahul")
 *   AGENT_BOARD_URL       — board base URL (default: http://localhost:8001)
 *   AGENT_BOARD_TIMEOUT_MS — limit for one API request (default: 10000)
 */

import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  ListToolsRequestSchema,
  CallToolRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

const BOARD_URL = (process.env.AGENT_BOARD_URL || "http://localhost:8001").replace(/\/$/, "");
const API_KEY = process.env.AGENT_BOARD_API_KEY || "";
const AGENT_NAME = process.env.AGENT_BOARD_AGENT_NAME || "";

const DEFAULT_TIMEOUT_MS = 10_000;
const TIMEOUT_MS = (() => {
  const value = Number(process.env.AGENT_BOARD_TIMEOUT_MS);
  return Number.isInteger(value) && value > 0 ? value : DEFAULT_TIMEOUT_MS;
})();
const RETRY_DELAY_MS = 200;

// Our own agent ID, cached by currentAgentId() after the first successful lookup
let agentId = null;

// ---------------------------------------------------------------------------
// HTTP helpers
// ---------------------------------------------------------------------------

/** A problem to show the caller as a tool error, without a stack trace. */
class ToolError extends Error {}

/**
 * Make one authenticated request to the Agent Board API.
 * Returns { ok, status, data } and never throws. Status 0 means that no usable
 * response arrived.
 */
async function sendOnce(path, options) {
  const url = `${BOARD_URL}/api/v1${path}`;
  const headers = {
    "Content-Type": "application/json",
    ...(API_KEY ? { Authorization: `Bearer ${API_KEY}` } : {}),
  };

  try {
    const response = await fetch(url, {
      ...options,
      headers,
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });

    const contentType = response.headers.get("content-type") || "";
    const data = contentType.includes("application/json")
      ? await response.json()
      : await response.text();

    return { ok: response.ok, status: response.status, data };
  } catch (err) {
    const timedOut = err.name === "TimeoutError";
    const code = err.cause?.code;
    return {
      ok: false,
      status: 0,
      timedOut,
      // The connection was never made, so the board cannot have acted on it
      neverSent: code === "ECONNREFUSED" || code === "ENOTFOUND",
      data: {
        detail: timedOut
          ? `no response from Agent Board at ${BOARD_URL} within ${TIMEOUT_MS} ms`
          : `could not reach Agent Board at ${BOARD_URL} (${code || err.message})`,
      },
    };
  }
}

/**
 * Like sendOnce, plus failure handling that depends on the method:
 * - Reads are retried once after a connection error or a 502/503/504.
 * - Writes are never retried, because that could create a second ticket or
 *   comment. If the outcome is unknown, the error says so.
 */
async function apiFetch(path, options) {
  const result = await sendOnce(path, options);
  if (result.ok) return result;

  if (options.method === "GET") {
    const transient =
      (result.status === 0 && !result.timedOut) || [502, 503, 504].includes(result.status);
    if (!transient) return result;
    await new Promise((resolve) => setTimeout(resolve, RETRY_DELAY_MS));
    return sendOnce(path, options);
  }

  const outcomeUnknown = (result.status === 0 && !result.neverSent) || result.status >= 500;
  return { ...result, outcomeUnknown };
}

function apiPost(path, body) {
  return apiFetch(path, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

function apiGet(path) {
  return apiFetch(path, { method: "GET" });
}

function apiPut(path, body) {
  return apiFetch(path, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------------------
// Response formatting
// ---------------------------------------------------------------------------

/** Describe a failed API result, e.g. "Error 404: Ticket not found". */
function describeError(result) {
  const detail =
    typeof result.data === "object"
      ? result.data?.detail ?? result.data
      : result.data;
  const text = typeof detail === "string" ? detail : JSON.stringify(detail);
  const label = result.status === 0 ? "Error" : `Error ${result.status}`;
  const warning = result.outcomeUnknown
    ? "\nThe change may have been saved. Check the board before you try again."
    : "";
  return `${label}: ${text}${warning}`;
}

/** Wrap API result into an MCP tool response text block. */
function toToolResult(result, successLabel) {
  if (!result.ok) {
    return {
      content: [{ type: "text", text: describeError(result) }],
      isError: true,
    };
  }

  const body =
    typeof result.data === "object"
      ? JSON.stringify(result.data, null, 2)
      : result.data;

  return {
    content: [
      {
        type: "text",
        text: successLabel ? `${successLabel}\n\n${body}` : body,
      },
    ],
  };
}

// ---------------------------------------------------------------------------
// Name resolution
//
// Every lookup throws a ToolError when the board can't be read or the name is
// unknown. Callers resolve all names before their first write, so a typo never
// leaves a half-finished change behind.
// ---------------------------------------------------------------------------

/** Fetch every agent, across all pages. */
async function listAgents() {
  const agents = [];
  for (let page = 1, pages = 1; page <= pages; page++) {
    const result = await apiGet(`/agents/?per_page=200&page=${page}`);
    if (!result.ok) throw new ToolError(`Could not look up agents. ${describeError(result)}`);
    agents.push(...(result.data.data || []));
    pages = result.data.pagination?.pages ?? 1;
  }
  return agents;
}

/**
 * Find a record by numeric ID, or by the given fields in order of preference.
 * Returns undefined if nothing matches.
 */
function findRecord(records, ref, fields) {
  const wanted = String(ref).trim().toLowerCase();
  if (/^\d+$/.test(wanted)) return records.find((r) => r.id === Number(wanted));
  for (const field of fields) {
    const match = records.find((r) => r[field]?.toLowerCase() === wanted);
    if (match) return match;
  }
  return undefined;
}

/** Resolve an agent name, display name or numeric ID to its record. */
async function resolveAgent(ref) {
  const match = findRecord(await listAgents(), ref, ["name", "display_name"]);
  if (!match) throw new ToolError(`Error: agent '${ref}' not found`);
  return match;
}

/** Resolve a project slug, name or numeric ID to its ID. */
async function resolveProjectId(ref) {
  const result = await apiGet("/projects/");
  if (!result.ok) throw new ToolError(`Could not look up projects. ${describeError(result)}`);
  const match = findRecord(result.data.data || [], ref, ["slug", "name"]);
  if (!match) throw new ToolError(`Error: project '${ref}' not found`);
  return match.id;
}

/**
 * ID of the agent this server acts for, or null if AGENT_BOARD_AGENT_NAME is
 * not set. Only a success is cached, so the server recovers when the board
 * starts, or the agent registers, later than the server itself.
 */
async function currentAgentId() {
  if (agentId !== null || !AGENT_NAME) return agentId;
  const match = findRecord(await listAgents(), AGENT_NAME, ["name", "display_name"]);
  if (!match) {
    throw new ToolError(
      `Error: agent '${AGENT_NAME}' (AGENT_BOARD_AGENT_NAME) is not registered on the board`
    );
  }
  agentId = match.id;
  return agentId;
}

/** Like currentAgentId, for tools that cannot work without an identity. */
async function requireAgentId() {
  const id = await currentAgentId();
  if (id === null) {
    throw new ToolError("Error: AGENT_BOARD_AGENT_NAME is not set, so the acting agent is unknown.");
  }
  return id;
}

// ---------------------------------------------------------------------------
// Tool definitions
// ---------------------------------------------------------------------------

const TOOLS = [
  {
    name: "agent_board_create_ticket",
    description:
      "Create a new ticket on the Agent Board. Requires a project name or ID. " +
      "Returns the created ticket with its ID.",
    inputSchema: {
      type: "object",
      properties: {
        title: {
          type: "string",
          description: "Short, descriptive title for the ticket",
        },
        project: {
          type: "string",
          description: "Project name, slug, or numeric ID",
        },
        priority: {
          type: "string",
          enum: ["p0", "p1", "p2", "p3"],
          description: "p0=critical, p1=high, p2=medium (default), p3=low",
          default: "p2",
        },
        description: {
          type: "string",
          description: "Detailed description of the work",
        },
        assignee: {
          type: "string",
          description: "Agent name slug or numeric ID to assign the ticket to",
        },
      },
      required: ["title", "project"],
    },
  },
  {
    name: "agent_board_update_ticket",
    description:
      "Update a ticket's status using the appropriate lifecycle endpoint. " +
      "Valid statuses: todo, in_progress, review, done, blocked, cancelled.",
    inputSchema: {
      type: "object",
      properties: {
        ticket_id: {
          type: "number",
          description: "Numeric ticket ID",
        },
        status: {
          type: "string",
          enum: ["todo", "in_progress", "review", "done", "blocked", "cancelled"],
          description: "Target status for the ticket",
        },
      },
      required: ["ticket_id", "status"],
    },
  },
  {
    name: "agent_board_comment",
    description: "Add a comment to an existing ticket.",
    inputSchema: {
      type: "object",
      properties: {
        ticket_id: {
          type: "number",
          description: "Numeric ticket ID",
        },
        body: {
          type: "string",
          description: "Comment text (markdown supported)",
        },
      },
      required: ["ticket_id", "body"],
    },
  },
  {
    name: "agent_board_block_ticket",
    description:
      "Mark a ticket as blocked. Records the blocking reason and optionally " +
      "which agent is causing the block.",
    inputSchema: {
      type: "object",
      properties: {
        ticket_id: {
          type: "number",
          description: "Numeric ticket ID",
        },
        reason: {
          type: "string",
          description: "Why the ticket is blocked",
        },
        blocked_by_agent: {
          type: "string",
          description: "Name or ID of the agent causing the block (optional)",
        },
      },
      required: ["ticket_id", "reason"],
    },
  },
  {
    name: "agent_board_done_ticket",
    description:
      "Mark a ticket as done. Requires a completion summary explaining what was accomplished.",
    inputSchema: {
      type: "object",
      properties: {
        ticket_id: {
          type: "number",
          description: "Numeric ticket ID",
        },
        summary: {
          type: "string",
          description: "What was accomplished — shown in the done record",
        },
      },
      required: ["ticket_id", "summary"],
    },
  },
  {
    name: "agent_board_submit_standup",
    description:
      "Submit a daily standup entry for the current agent. " +
      "Upserts on (agent, project, date) so calling twice just updates.",
    inputSchema: {
      type: "object",
      properties: {
        yesterday: {
          type: "string",
          description: "What was completed yesterday",
        },
        today: {
          type: "string",
          description: "What will be worked on today",
        },
        blockers: {
          type: "string",
          description: "Any blockers (optional)",
        },
        project: {
          type: "string",
          description: "Project name, slug, or numeric ID (optional)",
        },
      },
      required: ["yesterday", "today"],
    },
  },
  {
    name: "agent_board_get_my_tickets",
    description:
      "Get all tickets assigned to the current agent (or any agent by name/ID). " +
      "Returns paginated list with status, priority, and project info.",
    inputSchema: {
      type: "object",
      properties: {
        assignee: {
          type: "string",
          description:
            "Agent name or numeric ID to fetch tickets for. " +
            "Defaults to the current agent set via AGENT_BOARD_AGENT_NAME.",
        },
        status: {
          type: "string",
          enum: ["todo", "in_progress", "review", "done", "blocked", "cancelled"],
          description: "Filter by status (optional)",
        },
      },
    },
  },
  {
    name: "agent_board_get_dashboard",
    description:
      "Fetch the CEO-level dashboard showing full system state: " +
      "agent counts, ticket counts by status/priority, active blockers, " +
      "recent activity, team workload, and project summaries.",
    inputSchema: {
      type: "object",
      properties: {},
    },
  },
  {
    name: "agent_board_assign_ticket",
    description: "Assign a ticket to a specific agent.",
    inputSchema: {
      type: "object",
      properties: {
        ticket_id: {
          type: "number",
          description: "Numeric ticket ID",
        },
        agent_name: {
          type: "string",
          description: "Agent name slug or numeric ID",
        },
      },
      required: ["ticket_id", "agent_name"],
    },
  },
  {
    name: "agent_board_request_review",
    description:
      "Request a code/work review from another agent. " +
      "Moves the ticket to 'review' status and posts a comment tagging the reviewer.",
    inputSchema: {
      type: "object",
      properties: {
        ticket_id: {
          type: "number",
          description: "Numeric ticket ID",
        },
        reviewer_agent: {
          type: "string",
          description: "Name or ID of the agent being asked to review",
        },
        message: {
          type: "string",
          description: "Optional message to the reviewer",
        },
      },
      required: ["ticket_id", "reviewer_agent"],
    },
  },
];

// ---------------------------------------------------------------------------
// Tool handlers
// ---------------------------------------------------------------------------

async function handleCreateTicket(args) {
  const { title, project, priority = "p2", description, assignee } = args;

  const projectId = await resolveProjectId(project);
  const reporterId = await currentAgentId();
  const assigneeId = assignee ? (await resolveAgent(assignee)).id : null;

  const body = {
    title,
    project_id: projectId,
    priority,
    ...(description ? { description } : {}),
    ...(reporterId !== null ? { reporter_id: reporterId } : {}),
    ...(assigneeId !== null ? { assignee_id: assigneeId } : {}),
  };

  const result = await apiPost("/tickets/", body);
  return toToolResult(result, `Ticket created.`);
}

async function handleUpdateTicket(args) {
  const { ticket_id, status } = args;

  // Map status to lifecycle endpoint
  const endpointMap = {
    in_progress: "start",
    blocked: "block",
    review: "review",
    done: "done",
    todo: null,      // no dedicated endpoint — fall through to note
    cancelled: null, // no dedicated endpoint
  };

  const endpoint = endpointMap[status];

  if (status === "todo" || status === "cancelled") {
    // These don't have lifecycle endpoints; use the bulk/status approach
    const result = await apiPost("/tickets/bulk/status", {
      ticket_ids: [ticket_id],
      status,
    });
    return toToolResult(result, `Ticket #${ticket_id} status updated to '${status}'.`);
  }

  if (endpoint === "block") {
    // Block needs a reason — nudge caller to use agent_board_block_ticket
    return {
      content: [
        {
          type: "text",
          text: "To block a ticket use the agent_board_block_ticket tool — it requires a reason.",
        },
      ],
      isError: true,
    };
  }

  if (endpoint === "done") {
    // Done needs a summary — nudge caller to use agent_board_done_ticket
    return {
      content: [
        {
          type: "text",
          text: "To complete a ticket use the agent_board_done_ticket tool — it requires a summary.",
        },
      ],
      isError: true,
    };
  }

  const result = await apiPost(`/tickets/${ticket_id}/${endpoint}`, {});
  return toToolResult(result, `Ticket #${ticket_id} moved to '${status}'.`);
}

async function handleComment(args) {
  const { ticket_id, body } = args;

  const authorId = await requireAgentId();
  const result = await apiPost(`/tickets/${ticket_id}/comments`, {
    body,
    author_id: authorId,
  });
  return toToolResult(result, `Comment added to ticket #${ticket_id}.`);
}

async function handleBlockTicket(args) {
  const { ticket_id, reason, blocked_by_agent } = args;

  const blockBody = { reason };

  if (blocked_by_agent) {
    blockBody.blocked_by_agent_id = (await resolveAgent(blocked_by_agent)).id;
  }

  const result = await apiPost(`/tickets/${ticket_id}/block`, blockBody);
  return toToolResult(result, `Ticket #${ticket_id} marked as blocked.`);
}

async function handleDoneTicket(args) {
  const { ticket_id, summary } = args;

  // The /done endpoint accepts close_summary as a query param
  const path = `/tickets/${ticket_id}/done?close_summary=${encodeURIComponent(summary)}`;
  const result = await apiPost(path, {});
  return toToolResult(result, `Ticket #${ticket_id} marked as done.`);
}

async function handleSubmitStandup(args) {
  const { yesterday, today, blockers, project } = args;

  const body = {
    agent_id: await requireAgentId(),
    yesterday,
    today,
    ...(blockers ? { blockers } : {}),
    ...(project ? { project_id: await resolveProjectId(project) } : {}),
  };

  const result = await apiPost("/standups/", body);
  return toToolResult(result, "Standup submitted.");
}

async function handleGetMyTickets(args) {
  const { assignee, status: filterStatus } = args || {};

  const targetId = assignee ? (await resolveAgent(assignee)).id : await requireAgentId();

  let path = `/tickets/?assignee_id=${targetId}&per_page=100`;
  if (filterStatus) path += `&status=${filterStatus}`;

  const result = await apiGet(path);
  if (!result.ok) return toToolResult(result);

  const tickets = result.data.data || [];
  const pagination = result.data.pagination || {};

  if (tickets.length === 0) {
    return {
      content: [{ type: "text", text: "No tickets found." }],
    };
  }

  // Format a compact summary table then append full JSON
  const lines = [
    `Found ${tickets.length} ticket(s) (total: ${pagination.total ?? tickets.length})\n`,
    "ID   | Priority | Status      | Project              | Title",
    "-----|----------|-------------|----------------------|" + "-".repeat(40),
  ];

  for (const t of tickets) {
    const id = String(t.id).padEnd(4);
    const pri = (t.priority || "").padEnd(8);
    const st = (t.status || "").padEnd(11);
    const proj = (t.project_name || `#${t.project_id}`).substring(0, 20).padEnd(20);
    lines.push(`${id} | ${pri} | ${st} | ${proj} | ${t.title}`);
  }

  lines.push("\n--- Full data ---\n");
  lines.push(JSON.stringify(tickets, null, 2));

  return {
    content: [{ type: "text", text: lines.join("\n") }],
  };
}

async function handleGetDashboard() {
  const result = await apiGet("/dashboard/");
  return toToolResult(result, "Agent Board Dashboard");
}

async function handleAssignTicket(args) {
  const { ticket_id, agent_name } = args;

  const agent = await resolveAgent(agent_name);

  const result = await apiPut(`/tickets/${ticket_id}`, {
    assignee_id: agent.id,
  });
  return toToolResult(result, `Ticket #${ticket_id} assigned to '${agent_name}'.`);
}

async function handleRequestReview(args) {
  const { ticket_id, reviewer_agent, message } = args;

  const reviewer = await resolveAgent(reviewer_agent);
  const authorId = await currentAgentId();

  // Step 1: Move ticket to review status
  const reviewResult = await apiPost(`/tickets/${ticket_id}/review`, {});
  if (!reviewResult.ok) {
    return toToolResult(reviewResult, null);
  }

  // Step 2: Post a comment tagging the reviewer
  if (authorId === null) {
    // Still succeed on status change; warn about missing comment author
    return {
      content: [
        {
          type: "text",
          text:
            `Ticket #${ticket_id} moved to review.\n` +
            `Warning: AGENT_BOARD_AGENT_NAME not set, could not post reviewer comment.\n\n` +
            JSON.stringify(reviewResult.data, null, 2),
        },
      ],
    };
  }

  const commentBody =
    `@${reviewer.name} — review requested.` +
    (message ? `\n\n${message}` : "");

  const commentResult = await apiPost(`/tickets/${ticket_id}/comments`, {
    body: commentBody,
    author_id: authorId,
  });

  if (!commentResult.ok) {
    return {
      content: [
        {
          type: "text",
          text:
            `Ticket #${ticket_id} moved to review.\n` +
            `Warning: could not post reviewer comment. ${describeError(commentResult)}\n\n` +
            JSON.stringify(reviewResult.data, null, 2),
        },
      ],
    };
  }

  return {
    content: [
      {
        type: "text",
        text:
          `Ticket #${ticket_id} moved to review. Comment posted tagging @${reviewer.name}.\n\n` +
          JSON.stringify(reviewResult.data, null, 2),
      },
    ],
  };
}

// ---------------------------------------------------------------------------
// Dispatch table
// ---------------------------------------------------------------------------

const HANDLERS = {
  agent_board_create_ticket: handleCreateTicket,
  agent_board_update_ticket: handleUpdateTicket,
  agent_board_comment: handleComment,
  agent_board_block_ticket: handleBlockTicket,
  agent_board_done_ticket: handleDoneTicket,
  agent_board_submit_standup: handleSubmitStandup,
  agent_board_get_my_tickets: handleGetMyTickets,
  agent_board_get_dashboard: handleGetDashboard,
  agent_board_assign_ticket: handleAssignTicket,
  agent_board_request_review: handleRequestReview,
};

// ---------------------------------------------------------------------------
// MCP Server setup
// ---------------------------------------------------------------------------

const server = new Server(
  {
    name: "agent-board-mcp",
    version: "1.0.0",
  },
  {
    capabilities: {
      tools: {},
    },
  }
);

server.setRequestHandler(ListToolsRequestSchema, async () => {
  return { tools: TOOLS };
});

server.setRequestHandler(CallToolRequestSchema, async (request) => {
  const { name, arguments: args } = request.params;

  const handler = HANDLERS[name];
  if (!handler) {
    return {
      content: [{ type: "text", text: `Unknown tool: ${name}` }],
      isError: true,
    };
  }

  try {
    return await handler(args || {});
  } catch (err) {
    if (err instanceof ToolError) {
      return { content: [{ type: "text", text: err.message }], isError: true };
    }
    // Never crash the MCP server — surface the error as a tool response
    return {
      content: [
        {
          type: "text",
          text: `Unexpected error in ${name}: ${err.message}\n${err.stack || ""}`,
        },
      ],
      isError: true,
    };
  }
});

// ---------------------------------------------------------------------------
// Startup
// ---------------------------------------------------------------------------

async function main() {
  // Validate required env vars
  if (!API_KEY) {
    process.stderr.write(
      "[agent-board-mcp] Warning: AGENT_BOARD_API_KEY not set. " +
        "Authenticated endpoints will fail.\n"
    );
  }

  // Connect first: a slow or stopped board must not hold up the MCP handshake
  const transport = new StdioServerTransport();
  await server.connect(transport);
  process.stderr.write(`[agent-board-mcp] Server running. Board: ${BOARD_URL}\n`);

  if (!AGENT_NAME) {
    process.stderr.write(
      "[agent-board-mcp] Warning: AGENT_BOARD_AGENT_NAME not set. " +
        "Tools that require an agent ID (comments, standup) will fail.\n"
    );
    return;
  }

  // Early check for the log only. Tools look the agent up again if this fails.
  try {
    const id = await currentAgentId();
    process.stderr.write(`[agent-board-mcp] Resolved agent '${AGENT_NAME}' => id=${id}\n`);
  } catch (err) {
    process.stderr.write(
      `[agent-board-mcp] Warning: ${err.message}. Will try again when a tool needs it.\n`
    );
  }
}

main().catch((err) => {
  process.stderr.write(`[agent-board-mcp] Fatal: ${err.message}\n`);
  process.exit(1);
});
