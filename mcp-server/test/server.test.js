/**
 * Runs the real server as a subprocess and talks to it over stdio with the
 * official MCP client, against a fake board. No network, no running backend.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

import { FakeBoard } from "./fake-board.js";

const SERVER = fileURLToPath(new URL("../index.js", import.meta.url));
const TIMEOUT_MS = 300;

const AGENTS = [
  { id: 1, name: "writer", display_name: "Writer" },
  { id: 2, name: "reviewer", display_name: "Code Reviewer" },
];
const PROJECTS = [{ id: 7, name: "Demo Project", slug: "demo" }];

async function setup(t, { agents = AGENTS, name = "writer", boardUp = true, env = {} } = {}) {
  const board = await new FakeBoard({ agents, projects: PROJECTS }).start();
  if (!boardUp) await board.stop(); // keeps the port, so it can come back

  const client = new Client({ name: "test", version: "1.0.0" });
  t.after(async () => {
    await client.close();
    await board.stop();
  });
  await client.connect(
    new StdioClientTransport({
      command: process.execPath,
      args: [SERVER],
      stderr: "ignore",
      env: {
        AGENT_BOARD_URL: board.url,
        AGENT_BOARD_API_KEY: "test-key",
        AGENT_BOARD_AGENT_NAME: name,
        AGENT_BOARD_TIMEOUT_MS: String(TIMEOUT_MS),
        ...env,
      },
    })
  );

  const call = async (tool, args = {}) => {
    const result = await client.callTool(
      { name: `agent_board_${tool}`, arguments: args },
      undefined,
      { timeout: 5000 }
    );
    return { isError: Boolean(result.isError), text: result.content[0].text };
  };
  return { board, client, call };
}

// --- Identity ---------------------------------------------------------------

test("recovers its identity when the board comes up after the server", async (t) => {
  const { board, call } = await setup(t, { boardUp: false });

  const down = await call("comment", { ticket_id: 1, body: "hi" });
  assert.equal(down.isError, true);
  assert.match(down.text, /could not reach/i);

  await board.start();
  const up = await call("comment", { ticket_id: 1, body: "hi" });
  assert.equal(up.isError, false, up.text);
  assert.equal(board.sent("POST", "/tickets/1/comments")[0].body.author_id, 1);
});

test("picks up an agent that registers after the server started", async (t) => {
  const { board, call } = await setup(t, { agents: [] });

  const before = await call("submit_standup", { yesterday: "a", today: "b" });
  assert.equal(before.isError, true);
  assert.match(before.text, /'writer'.*not registered/);

  board.agents = AGENTS;
  const after = await call("submit_standup", { yesterday: "a", today: "b" });
  assert.equal(after.isError, false, after.text);
  assert.equal(board.sent("POST", "/standups/")[0].body.agent_id, 1);
});

test("a hanging board does not hold up the MCP handshake", async (t) => {
  const board = await new FakeBoard().start();
  board.fail("GET", "/agents/", "hang");
  const client = new Client({ name: "test", version: "1.0.0" });
  t.after(async () => {
    await client.close();
    await board.stop();
  });

  await client.connect(
    new StdioClientTransport({
      command: process.execPath,
      args: [SERVER],
      stderr: "ignore",
      env: {
        AGENT_BOARD_URL: board.url,
        AGENT_BOARD_AGENT_NAME: "writer",
        AGENT_BOARD_TIMEOUT_MS: "60000",
      },
    }),
    { timeout: 5000 }
  );
  assert.equal((await client.listTools()).tools.length, 10);
});

// --- Name lookup ------------------------------------------------------------

test("finds agents beyond the first page of 200", async (t) => {
  const many = Array.from({ length: 450 }, (_, i) => ({
    id: i + 1,
    name: `agent-${i + 1}`,
    display_name: `Agent ${i + 1}`,
  }));
  const { board, call } = await setup(t, { agents: many, name: "agent-450" });

  const result = await call("assign_ticket", { ticket_id: 3, agent_name: "agent-430" });
  assert.equal(result.isError, false, result.text);
  assert.equal(board.sent("PUT", "/tickets/3")[0].body.assignee_id, 430);

  await call("comment", { ticket_id: 3, body: "hi" });
  assert.equal(board.sent("POST", "/tickets/3/comments")[0].body.author_id, 450);
});

test("an exact name wins over another agent's display name", async (t) => {
  const { board, call } = await setup(t, {
    agents: [
      { id: 10, name: "other", display_name: "reviewer" },
      { id: 11, name: "reviewer", display_name: "Somebody" },
    ],
    name: "other",
  });
  await call("assign_ticket", { ticket_id: 1, agent_name: "reviewer" });
  assert.equal(board.sent("PUT", "/tickets/1")[0].body.assignee_id, 11);
});

for (const [tool, args, pattern] of [
  ["create_ticket", { title: "T", project: "demo", assignee: "typo" }, /agent 'typo' not found/],
  ["create_ticket", { title: "T", project: "typo" }, /project 'typo' not found/],
  ["block_ticket", { ticket_id: 1, reason: "r", blocked_by_agent: "typo" }, /agent 'typo' not found/],
  ["submit_standup", { yesterday: "a", today: "b", project: "typo" }, /project 'typo' not found/],
  ["assign_ticket", { ticket_id: 1, agent_name: "typo" }, /agent 'typo' not found/],
  ["request_review", { ticket_id: 1, reviewer_agent: "typo" }, /agent 'typo' not found/],
]) {
  test(`${tool} rejects an unknown name and writes nothing: ${JSON.stringify(args)}`, async (t) => {
    const { board, call } = await setup(t);
    const result = await call(tool, args);
    assert.equal(result.isError, true);
    assert.match(result.text, pattern);
    assert.deepEqual(board.writes, []);
  });
}

test("a failed lookup is reported as a failure, not as 'not found'", async (t) => {
  const { board, call } = await setup(t);
  board.fail("GET", "/projects/", 500);
  const result = await call("create_ticket", { title: "T", project: "demo" });
  assert.equal(result.isError, true);
  assert.match(result.text, /500/);
  assert.doesNotMatch(result.text, /not found/);
  assert.deepEqual(board.writes, []);
});

// --- Timeouts and retries ---------------------------------------------------

test("a read is retried once after a dropped connection", async (t) => {
  const { board, call } = await setup(t);
  board.fail("GET", "/projects/", "drop", 1);
  const result = await call("create_ticket", { title: "T", project: "demo" });
  assert.equal(result.isError, false, result.text);
  assert.equal(board.sent("GET", "/projects/").length, 2);
});

for (const mode of ["hang", "drop", 503]) {
  test(`a write is sent once and flagged as uncertain (${mode})`, async (t) => {
    const { board, call } = await setup(t);
    board.fail("POST", "/tickets/", mode);
    const result = await call("create_ticket", { title: "T", project: "demo" });
    assert.equal(result.isError, true);
    assert.match(result.text, /may have been saved/);
    assert.equal(board.sent("POST", "/tickets/").length, 1);
  });
}

test("a rejected write is not flagged as uncertain", async (t) => {
  const { board, call } = await setup(t);
  board.fail("POST", "/tickets/1/review", 422);
  const result = await call("update_ticket", { ticket_id: 1, status: "review" });
  assert.equal(result.text, "Error 422: injected failure");
});

test("an invalid timeout setting falls back to the default", async (t) => {
  const { call } = await setup(t, { env: { AGENT_BOARD_TIMEOUT_MS: "soon" } });
  const result = await call("create_ticket", { title: "T", project: "demo" });
  assert.equal(result.isError, false, result.text);
});

// --- Requests the board receives --------------------------------------------

test("create_ticket sends resolved IDs", async (t) => {
  const { board, call } = await setup(t);
  await call("create_ticket", {
    title: "T", project: "Demo Project", priority: "p1", assignee: "code reviewer",
  });
  assert.deepEqual(board.writes[0].body, {
    title: "T", project_id: 7, priority: "p1", reporter_id: 1, assignee_id: 2,
  });
});

test("done_ticket keeps special characters in the summary", async (t) => {
  const { board, call } = await setup(t);
  const summary = "Fixed A&B = 100% #1?\nSecond line";
  await call("done_ticket", { ticket_id: 4, summary });
  assert.equal(board.sent("POST", "/tickets/4/done")[0].query.get("close_summary"), summary);
});

test("request_review given an ID tags the reviewer by name", async (t) => {
  const { board, call } = await setup(t);
  const result = await call("request_review", { ticket_id: 5, reviewer_agent: "2" });
  assert.equal(result.isError, false, result.text);
  assert.equal(board.sent("POST", "/tickets/5/review").length, 1);
  assert.match(board.sent("POST", "/tickets/5/comments")[0].body.body, /^@reviewer /);
});
