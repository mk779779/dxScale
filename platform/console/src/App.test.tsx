// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";
const overview = {
  tenant: {
    id: "tenant-test",
    name: "Test workspace",
    roles: ["viewer"],
    active_runs: 0,
    concurrency_limit: 2,
    budget_usd: "10.00",
    spent_usd: "0.00",
    reserved_usd: "0.00",
    allowed_tools: [],
  },
  counts: { agents: 0, versions: 0, sessions: 0, runs: 0 },
  run_states: { queued: 0, running: 0, completed: 0, failed: 0, cancelled: 0 },
  recent_runs: [],
};
beforeEach(() => {
  location.hash = "";
  HTMLElement.prototype.scrollIntoView = vi.fn();
  for (const storage of ["localStorage", "sessionStorage"]) {
    vi.stubGlobal(storage, {
      length: 0,
      setItem: vi.fn(() => {
        throw new Error("Credentials must not be persisted");
      }),
      getItem: vi.fn(() => null),
      clear: vi.fn(),
      removeItem: vi.fn(),
    });
  }
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true,
    value: function () {
      this.setAttribute("open", "");
    },
  });
});
afterEach(() => {
  cleanup();
  document.querySelector('meta[name="dxscale-auth"]')?.remove();
  vi.unstubAllGlobals();
});
function mockApi(roles = ["viewer"]) {
  const f = vi
    .fn()
    .mockImplementation((path: string) =>
      Promise.resolve(
        new Response(
          JSON.stringify(
            path === "/v1/console/overview"
              ? { ...overview, tenant: { ...overview.tenant, roles } }
              : { items: [], next_cursor: null },
          ),
          { headers: { "content-type": "application/json" } },
        ),
      ),
    );
  vi.stubGlobal("fetch", f);
  return f;
}
async function connect() {
  const user = userEvent.setup();
  await user.type(
    screen.getByLabelText("Tenant API key"),
    "test-memory-only-key{Enter}",
  );
  await screen.findByRole("heading", { name: "Overview" });
  return user;
}
describe("console interactions", () => {
  it("does not request API data before connection; connects by keyboard and keeps credentials out of browser storage", async () => {
    const f = mockApi();
    render(<App />);
    expect(f).not.toHaveBeenCalled();
    await connect();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(location.href).not.toContain("test-memory-only-key");
    expect(
      f.mock.calls.every(
        (call) =>
          call[1].headers.Authorization === "Bearer test-memory-only-key",
      ),
    ).toBe(true);
  });
  it("disables mutation controls for read-only roles and clears workspace on disconnect", async () => {
    mockApi();
    render(<App />);
    const user = await connect();
    expect(
      (
        screen.getByRole("button", {
          name: "Deploy agent",
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
    expect(
      (screen.getByRole("button", { name: /Launch run/ }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    await user.click(screen.getByRole("button", { name: "Disconnect" }));
    expect(screen.queryByText("Test workspace")).toBeNull();
    expect(screen.getByLabelText("Tenant API key")).toHaveProperty("value", "");
  });
  it("shows honest authentication errors without entering a workspace", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response('{"error":{"code":"invalid_key"}}', { status: 401 }),
        ),
    );
    render(<App />);
    const user = userEvent.setup();
    await user.type(
      screen.getByLabelText("Tenant API key"),
      "wrong-key{Enter}",
    );
    expect(await screen.findByRole("alert")).toHaveProperty(
      "textContent",
      expect.stringContaining("Key rejected"),
    );
    expect(screen.queryByRole("navigation")).toBeNull();
  });
  it("toggles the monochrome theme and opens an accessible deployment dialog", async () => {
    mockApi(["admin"]);
    render(<App />);
    const user = await connect();
    await user.click(
      screen.getByRole("button", { name: "Toggle color theme" }),
    );
    expect(document.documentElement.dataset.theme).toBe("light");
    await user.click(screen.getByRole("button", { name: "Deploy agent" }));
    const image = screen.getByLabelText(
      "Approved image digest",
    ) as HTMLInputElement;
    await user.type(image, "image:latest");
    expect(image.checkValidity()).toBe(false);
    expect(screen.getByRole("dialog")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Close dialog" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });
  it("uses version limits and preserves a submission key and session when retrying a launch", async () => {
    let submissions = 0;
    const fetcher = vi
      .fn()
      .mockImplementation((path: string, options: RequestInit) => {
        let body: unknown = { items: [], next_cursor: null };
        let status = 200;
        if (path === "/v1/console/overview")
          body = {
            ...overview,
            tenant: { ...overview.tenant, roles: ["admin"] },
          };
        else if (path.includes("/versions?"))
          body = {
            items: [
              {
                id: "version-1",
                agent_id: "agent-1",
                image: "registry/image@sha256:" + "a".repeat(64),
                entrypoint: ["agent"],
                allowed_tools: [],
                manifest: {
                  limits: {
                    timeout_seconds: 240,
                    max_cost_usd: 2,
                    memory_mb: 512,
                    cpus: 0.5,
                    pids_limit: 64,
                  },
                },
              },
            ],
            next_cursor: null,
          };
        else if (path.startsWith("/v1/agents?"))
          body = {
            items: [{ id: "agent-1", name: "Bounded agent", version_count: 1 }],
            next_cursor: null,
          };
        else if (path === "/v1/sessions" && options.method === "POST")
          body = { id: "session-1" };
        else if (path === "/v1/sessions/session-1/runs") {
          submissions++;
          status = submissions === 1 ? 503 : 202;
          body =
            submissions === 1
              ? { error: { code: "temporarily_unavailable" } }
              : { id: "run-1", status: "queued" };
        }
        return Promise.resolve(
          new Response(JSON.stringify(body), {
            status,
            headers: { "content-type": "application/json" },
          }),
        );
      });
    vi.stubGlobal("fetch", fetcher);
    render(<App />);
    const user = await connect();
    await user.click(screen.getByRole("button", { name: /Launch run/ }));
    await screen.findByRole("option", { name: "Bounded agent" });
    await user.selectOptions(screen.getByLabelText("Agent"), "agent-1");
    await screen.findByRole("option", { name: "version-1" });
    await user.selectOptions(
      screen.getByLabelText("Immutable version"),
      "version-1",
    );
    expect(screen.getByLabelText("Timeout (seconds)")).toHaveProperty(
      "value",
      "240",
    );
    expect(screen.getByLabelText("Maximum cost (USD)")).toHaveProperty(
      "value",
      "2",
    );
    expect(screen.getByLabelText("Maximum cost (USD)")).toHaveProperty(
      "max",
      "2",
    );
    await user.type(screen.getByLabelText("Task"), "Test task");
    await user.click(screen.getByRole("button", { name: "Launch run →" }));
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Launch run →" }));
    await waitFor(() => expect(submissions).toBe(2));
    const calls = fetcher.mock.calls.filter(
      (call) => call[0] === "/v1/sessions/session-1/runs",
    );
    expect(calls[0][1].headers["Idempotency-Key"]).toBe(
      calls[1][1].headers["Idempotency-Key"],
    );
    expect(JSON.parse(calls[0][1].body).limits.max_cost_usd).toBe(2);
    expect(
      fetcher.mock.calls.filter(
        (call) => call[0] === "/v1/sessions" && call[1].method === "POST",
      ),
    ).toHaveLength(1);
  });
  it("ignores an aborted tenant response after disconnect", async () => {
    let resolve: ((response: Response) => void) | undefined;
    let calls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(() => {
        calls++;
        if (calls === 1)
          return Promise.resolve(new Response(JSON.stringify(overview)));
        return new Promise<Response>((done) => {
          resolve = done;
        });
      }),
    );
    render(<App />);
    const user = await connect();
    await user.click(screen.getByRole("button", { name: "Disconnect" }));
    resolve?.(
      new Response(
        JSON.stringify({
          ...overview,
          tenant: { ...overview.tenant, name: "Stale tenant" },
        }),
      ),
    );
    await waitFor(() => expect(screen.queryByText("Stale tenant")).toBeNull());
    expect(
      screen.getByRole("button", { name: "Connect workspace →" }),
    ).toBeTruthy();
  });
});

it("retains full task and limits after a cancellation acknowledgement", async () => {
  const run = {
    id: "cancel-run",
    session_id: "s1",
    agent_version_id: "v1",
    status: "running",
    cancel_requested: false,
    created_at: "2026-11-18T00:00:00Z",
    result: null,
    task: "Preserve this full execution task",
    limits: { timeout_seconds: 240, max_cost_usd: 2 },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockImplementation((path: string) => {
      if (path.endsWith("/events"))
        return Promise.resolve(new Response("", { status: 403 }));
      let body: unknown = [];
      if (path === "/v1/console/overview")
        body = {
          ...overview,
          tenant: { ...overview.tenant, roles: ["admin"] },
          recent_runs: [
            { ...run, task_preview: "Open cancellation regression" },
          ],
        };
      else if (path === "/v1/console/runs/cancel-run") body = run;
      else if (path.endsWith("/cancel")) {
        const { task: _task, limits: _limits, ...ack } = run;
        body = { ...ack, cancel_requested: true };
      }
      return Promise.resolve(
        new Response(JSON.stringify(body), {
          headers: { "content-type": "application/json" },
        }),
      );
    }),
  );
  render(<App />);
  const user = await connect();
  await user.click(
    screen.getByRole("link", { name: "Open cancellation regression" }),
  );
  await user.click(await screen.findByRole("button", { name: "Cancel run" }));
  await screen.findByRole("button", { name: "Cancellation requested" });
  await user.click(screen.getByRole("tab", { name: "Configuration" }));
  expect(screen.getByText("Preserve this full execution task")).toBeTruthy();
  expect(screen.getByText(/"timeout_seconds": 240/)).toBeTruthy();
});

it("opens the approved local admin workspace without a key form, including remount", async () => {
  const meta = document.createElement("meta");
  meta.name = "dxscale-auth";
  meta.content = "local-admin";
  document.head.append(meta);
  const f = vi.fn().mockImplementation((path: string) =>
    Promise.resolve(
      new Response(
        JSON.stringify(
          path === "/v1/console/session"
            ? { mode: "local_admin" }
            : path === "/v1/console/samples"
              ? { items: [] }
              : {
                  ...overview,
                  tenant: { ...overview.tenant, roles: ["admin"] },
                },
        ),
        { headers: { "content-type": "application/json" } },
      ),
    ),
  );
  vi.stubGlobal("fetch", f);
  const first = render(<App />);
  await screen.findByRole("heading", { name: "Overview" });
  expect(screen.queryByLabelText("Tenant API key")).toBeNull();
  expect(
    (screen.getByRole("button", { name: /Launch run/ }) as HTMLButtonElement)
      .disabled,
  ).toBe(false);
  expect(
    (screen.getByRole("button", { name: "Deploy agent" }) as HTMLButtonElement)
      .disabled,
  ).toBe(false);
  expect(screen.queryByRole("button", { name: /refresh|reload/i })).toBeNull();
  first.unmount();
  render(<App />);
  await screen.findByRole("heading", { name: "Overview" });
  expect(screen.queryByLabelText("Tenant API key")).toBeNull();
  expect(
    f.mock.calls.every(
      ([, options]) =>
        options.credentials === "same-origin" && !options.headers.Authorization,
    ),
  ).toBe(true);
});
