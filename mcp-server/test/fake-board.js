/**
 * In-memory stand-in for the Agent Board API, on a random localhost port.
 * It pages /agents/ the way the real route does and records every request, so
 * tests can check what was (and was not) sent.
 */
import http from "node:http";

export class FakeBoard {
  constructor({ agents = [], projects = [] } = {}) {
    this.agents = agents;
    this.projects = projects;
    this.requests = [];
    this.faults = [];
    this.port = 0;
  }

  /**
   * Make the next `times` requests matching method + path misbehave.
   * mode: "hang" (never answer), "drop" (close the socket) or an HTTP status.
   */
  fail(method, path, mode, times = Infinity) {
    this.faults.push({ method, path, mode, times });
  }

  sent(method, path) {
    return this.requests.filter((r) => r.method === method && r.path === path);
  }

  get writes() {
    return this.requests.filter((r) => r.method !== "GET");
  }

  get url() {
    return `http://127.0.0.1:${this.port}`;
  }

  async start() {
    this.server = http.createServer((req, res) => this.#handle(req, res));
    await new Promise((resolve) => this.server.listen(this.port, "127.0.0.1", resolve));
    this.port = this.server.address().port;
    return this;
  }

  async stop() {
    if (!this.server) return;
    const closed = new Promise((resolve) => this.server.close(resolve));
    this.server.closeAllConnections();
    await closed;
    this.server = null;
  }

  async #handle(req, res) {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const url = new URL(req.url, this.url);
    const path = url.pathname.replace("/api/v1", "");
    const body = raw ? JSON.parse(raw) : null;
    this.requests.push({ method: req.method, path, query: url.searchParams, body });

    const fault = this.faults.find(
      (f) => f.method === req.method && f.path === path && f.times > 0
    );
    if (fault) {
      fault.times -= 1;
      if (fault.mode === "hang") return;
      if (fault.mode === "drop") return void req.socket.destroy();
      return this.#json(res, fault.mode, { detail: "injected failure" });
    }

    if (req.method === "GET" && path === "/agents/") {
      return this.#json(res, 200, this.#page(this.agents, url.searchParams));
    }
    if (req.method === "GET" && path === "/projects/") {
      return this.#json(res, 200, { data: this.projects });
    }
    if (req.method === "GET" && path === "/tickets/") {
      return this.#json(res, 200, this.#page([], url.searchParams));
    }
    if (req.method === "GET") return this.#json(res, 404, { detail: "Not Found" });
    return this.#json(res, req.method === "POST" ? 201 : 200, { id: 1, ...body });
  }

  #page(rows, query) {
    const page = Number(query.get("page") || 1);
    const perPage = Number(query.get("per_page") || 50);
    return {
      data: rows.slice((page - 1) * perPage, page * perPage),
      pagination: {
        page,
        per_page: perPage,
        total: rows.length,
        pages: Math.max(1, Math.ceil(rows.length / perPage)),
      },
    };
  }

  #json(res, status, data) {
    res.writeHead(status, { "Content-Type": "application/json" });
    res.end(JSON.stringify(data));
  }
}
