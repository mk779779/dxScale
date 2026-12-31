// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";
import type { Run } from "./types";

const sample = {
  id: "langgraph",
  name: "LangGraph sample",
  description: "Add two integers without a model provider.",
  example_task: '{"a":2,"b":40}',
  limits: {
    timeout_seconds: 60,
    memory_mb: 256,
    cpus: 0.5,
    max_cost_usd: 0.01,
    pids_limit: 64,
  },
};
const deployment = { agent_id: "sample-agent", agent_version_id: "sample-v1" };
const runId = "sample-run";
const sessionId = "sample-session";
const operator = "synthetic-operator";
const reader = "synthetic-reader";
const task = '{"a":19,"b":23}';

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function installTransport({
  configured = true,
  deployUnavailable = false,
  admissionUncertain = false,
} = {}) {
  let deployed = false;
  let saved: Run | undefined;
  const attempts: { session: RequestInit[]; run: RequestInit[] } = {
    session: [],
    run: [],
  };
  let stream: ReadableStreamDefaultController<Uint8Array> | undefined;
  let sequence = 0;
  const fetcher = vi.fn(async (path: string, options: RequestInit) => {
    const headers = new Headers(options.headers);
    const auth = headers.get("Authorization");
    if (auth !== `Bearer ${operator}` && auth !== `Bearer ${reader}`)
      return json({ error: { code: "invalid_credentials" } }, 401);
    const owner = auth === `Bearer ${operator}`;
    const tenantId = owner ? "tenant-operator" : "tenant-reader";
    if (
      (path.startsWith("/v1/console/samples") ||
        (path.startsWith("/v1/sessions") && options.method === "POST")) &&
      headers.get("X-DxScale-Expected-Workspace") !== tenantId
    )
      return json({ error: { code: "workspace_mismatch" } }, 409);
    const recent =
      owner && saved ? [{ ...saved, task_preview: saved.task }] : [];
    if (path === "/v1/console/overview")
      return json({
        tenant: {
          id: tenantId,
          name: owner ? "Sample workspace" : "Separate workspace",
          roles: owner ? ["deployer", "runner"] : ["viewer"],
          active_runs: 0,
          concurrency_limit: 2,
          budget_usd: "1.00",
          reserved_usd: "0.00",
          spent_usd: "0.00",
          allowed_tools: [],
        },
        counts: { agents: 0, versions: 0, sessions: 0, runs: recent.length },
        run_states: {
          queued: 0,
          running: 0,
          completed: 0,
          failed: 0,
          cancelled: 0,
        },
        recent_runs: recent,
      });
    if (path === "/v1/console/samples")
      return json({
        items: configured
          ? [
              {
                ...sample,
                ...(owner && deployed
                  ? deployment
                  : { agent_id: null, agent_version_id: null }),
              },
            ]
          : [],
      });
    if (
      path === "/v1/console/samples/langgraph/deploy" &&
      options.method === "POST"
    ) {
      if (!owner) return json({ error: { code: "forbidden" } }, 403);
      if (deployUnavailable)
        return json({ error: { code: "unapproved_image" } }, 422);
      deployed = true;
      return json(deployment);
    }
    if (path === "/v1/sessions" && owner && options.method === "POST") {
      attempts.session.push(options);
      return json({ id: sessionId }, 201);
    }
    if (
      path === `/v1/sessions/${sessionId}/runs` &&
      owner &&
      options.method === "POST"
    ) {
      attempts.run.push(options);
      if (attempts.run.length === 1) {
        saved = {
          id: runId,
          ...deployment,
          session_id: sessionId,
          status: "queued",
          cancel_requested: false,
          created_at: "2026-12-31T00:00:00Z",
          task: JSON.parse(String(options.body)).task,
          result: null,
        };
        if (admissionUncertain)
          return json({ error: { code: "response_unavailable" } }, 503);
      }
      return json(saved, 202);
    }
    if (path.startsWith("/v1/runs?"))
      return json({ items: recent, next_cursor: null });
    if (path === `/v1/console/runs/${runId}` && owner && saved)
      return json(saved);
    if (path === `/v1/runs/${runId}/artifacts` && owner) return json([]);
    if (path === `/v1/runs/${runId}/events` && owner && saved) {
      return new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            if (["completed", "failed"].includes(saved!.status))
              controller.close();
            else {
              stream = controller;
              options.signal?.addEventListener(
                "abort",
                () => {
                  if (stream === controller) {
                    stream = undefined;
                    controller.close();
                  }
                },
                { once: true },
              );
            }
          },
        }),
        { headers: { "Content-Type": "text/event-stream" } },
      );
    }
    return json({ error: { code: "not_found" } }, 404);
  });
  vi.stubGlobal("fetch", fetcher);
  return {
    fetcher,
    attempts,
    async advance(status: string, type: string, result: Run["result"] = null) {
      await waitFor(() => expect(stream).toBeDefined(), { timeout: 3000 });
      if (!saved || !stream) throw new Error("No active synthetic run");
      saved = { ...saved, status, result };
      const event = { sequence: ++sequence, type, payload: {} };
      stream.enqueue(
        new TextEncoder().encode(
          `id: ${event.sequence}\nevent: execution\ndata: ${JSON.stringify(event)}\n\n`,
        ),
      );
      if (["completed", "failed"].includes(status)) {
        stream.close();
        stream = undefined;
      }
    },
  };
}

async function connect(key = operator) {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Tenant API key"), `${key}{Enter}`);
  await screen.findByRole("navigation");
  return user;
}

beforeEach(() => {
  location.hash = "";
  HTMLElement.prototype.scrollIntoView = vi.fn();
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value() {
      this.setAttribute("open", "");
    },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("deploys the approved sample, resumes an uncertain submission, and reopens saved output in its workspace", async () => {
  const transport = installTransport({ admissionUncertain: true });
  const first = render(<App />);
  const user = await connect();
  await screen.findByRole("heading", { name: sample.name });
  await user.click(screen.getByRole("button", { name: "Deploy sample" }));
  expect(
    transport.fetcher.mock.calls.find(([path]) =>
      path.endsWith("/deploy"),
    )?.[1],
  ).toMatchObject({ method: "POST", body: "{}" });
  const editor = await screen.findByLabelText("Task");
  expect(editor).toHaveProperty("value", sample.example_task);
  await user.clear(editor);
  await user.paste(task);
  const submit = () =>
    user.click(screen.getByRole("button", { name: "Run sample" }));
  await submit();
  await screen.findByRole("alert");
  expect(editor).toHaveProperty("value", task);
  await submit();
  await screen.findByRole("heading", { name: "Run details" });
  await screen.findByText(/^queued$/i);
  await transport.advance("running", "run.running");
  await screen.findByText(/^running$/i, {}, { timeout: 6000 });
  await transport.advance("completed", "tool.completed", {
    status: "completed",
    cost_usd: 0,
    result: { value: 42, tool: "add_numbers" },
  });
  await screen.findByText(/^completed$/i);
  expect(await screen.findByText(/"value": 42/)).toBeTruthy();
  await user.click(screen.getByRole("tab", { name: /Events/ }));
  expect(await screen.findByText("tool.completed")).toBeTruthy();

  const { session, run } = transport.attempts;
  expect(session).toHaveLength(1);
  expect(JSON.parse(String(session[0].body))).toEqual({});
  expect(run).toHaveLength(2);
  expect(run[1].body).toBe(run[0].body);
  expect(JSON.parse(String(run[0].body))).toEqual({
    agent_version_id: deployment.agent_version_id,
    task,
    limits: sample.limits,
  });
  const keys = run.map(({ headers }) =>
    new Headers(headers).get("Idempotency-Key"),
  );
  expect(keys[0]).toBeTruthy();
  expect(keys[1]).toBe(keys[0]);
  expect(
    transport.fetcher.mock.calls.every(
      ([path, options]) =>
        path.startsWith("/v1/") &&
        options.redirect === "error" &&
        options.credentials === "omit",
    ),
  ).toBe(true);

  await user.click(screen.getByRole("link", { name: "Runs" }));
  await user.click(await screen.findByRole("link", { name: task }));
  await screen.findByRole("heading", { name: "Run details" });
  first.unmount();
  const reopened = render(<App />);
  await connect();
  await screen.findByText(/^completed$/i);
  expect(await screen.findByText(/"value": 42/)).toBeTruthy();

  reopened.unmount();
  render(<App />);
  await connect(reader);
  expect(await screen.findByRole("alert")).toHaveProperty(
    "textContent",
    expect.stringMatching(/not found|404/i),
  );
  expect(screen.queryByText(/"value": 42/)).toBeNull();
  expect(screen.queryByText(task)).toBeNull();
}, 15000);

it("explains a missing sample and leaves the approved image workflow available", async () => {
  const transport = installTransport({ configured: false });
  render(<App />);
  await connect();
  expect(await screen.findByText(/no approved samples?/i)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Deploy agent" })).toHaveProperty(
    "disabled",
    false,
  );
  expect(screen.queryByRole("button", { name: "Deploy sample" })).toBeNull();
  expect(
    transport.fetcher.mock.calls.filter(([path]) => path.endsWith("/deploy")),
  ).toHaveLength(0);
});

it("reports a rejected sample deployment and leaves it available to retry", async () => {
  installTransport({ deployUnavailable: true });
  render(<App />);
  const user = await connect();
  await user.click(
    await screen.findByRole("button", { name: "Deploy sample" }),
  );
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Deploy sample" })).toHaveProperty(
    "disabled",
    false,
  );
  expect(screen.queryByRole("button", { name: "Run sample" })).toBeNull();
});

it("keeps failed sample runs inspectable and shows the engine error code", async () => {
  const transport = installTransport();
  render(<App />);
  const user = await connect();
  await user.click(
    await screen.findByRole("button", { name: "Deploy sample" }),
  );
  await user.click(await screen.findByRole("button", { name: "Run sample" }));
  await screen.findByText(/^queued$/i);
  await transport.advance("failed", "run.failed", {
    status: "failed",
    cost_usd: 0,
    error_code: "invalid_task",
  });
  await screen.findByText(/^failed$/i);
  expect((await screen.findAllByText(/invalid_task/)).length).toBeGreaterThan(
    0,
  );
});
